from __future__ import annotations

from datetime import datetime, timezone
import html
import logging
import re
import time
from typing import Any, Dict, List, Optional

import httpx
from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.config import settings
from src.ui_icons import (
    btn,
    ico,
    safe_answer,
    safe_edit_reply_markup,
    safe_edit_text,
    safe_send_message,
)
from src.vacancies.access import evaluate_user_access
from src.vacancies.antifraud import (
    FL_LLM_DAILY_QUOTA,
    LLM_DAILY_QUOTA,
    BaitAnalysis,
    evaluate_vacancy_antifraud,
)
from src.vacancies.dispatcher import (
    CATEGORY_LABELS_RU,
    VacCardCB,
    VacReportCB,
    build_vacancy_dm_keyboard,
    build_vacancy_dm_text,
    can_mute_employer,
    dispatch_pending_deliveries,
)
from src.vacancies.matcher import match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy, compute_vacancy_content_hash
from src.vacancies.sources import (
    fetch_habr_remote_vacancies,
    fetch_hh_remote_vacancies,
    fetch_tg_job_channels,
)

_ORIG_FETCH_HH = fetch_hh_remote_vacancies
_ORIG_FETCH_HABR = fetch_habr_remote_vacancies
from src.vacancies.storage import (
    DEFAULT_USER_FILTER_VALUES,
    VacUser,
    VacUserFilter,
    get_vacancy_storage,
    normalize_username,
)
from src.vacancies.worker import (
    VACANCY_STATS,
    parse_tg_channels_csv,
    run_vacancy_ingest_cycle,
)

logger = logging.getLogger(__name__)

vacancies_router = Router(name="vacancies")


class VacAccessCB(CallbackData, prefix="vac_acc"):
    action: str  # "approve" | "reject"
    user_id: int


class VacSettingsCB(CallbackData, prefix="vac_cfg"):
    action: str
    value: str = ""


class VacAdminModCB(CallbackData, prefix="vac_mod"):
    action: str  # "ban_emp" | "false_pos"
    vacancy_id: int


class VacAdminPanelCB(CallbackData, prefix="vac_adm"):
    action: str  # "main" | "status" | "run_now" | "peek" | "access" | "blocklist" | "purge" | ...
    value: str = ""


_ADMIN_PENDING_INPUT: Dict[int, Dict[str, Any]] = {}
_JOBS_PENDING_INPUT: Dict[int, Dict[str, Any]] = {}
_MAX_KEYWORDS_INPUT_CHARS = 400


_CATEGORY_ORDER: List[str] = [
    "support_chat",
    "moderator",
    "assistant",
    "it",
    "design_marketing",
    "sales",
    "other",
]

_SALARY_PRESETS: List[tuple[str, int]] = [
    ("Любая", 0),
    ("30к", 30_000),
    ("45к", 45_000),
    ("60к", 60_000),
    ("80к", 80_000),
    ("100к", 100_000),
    ("150к", 150_000),
]

_TZ_PRESETS: List[tuple[str, int]] = [
    ("МСК-1 (UTC+2)", 2),
    ("МСК (UTC+3)", 3),
    ("МСК+1 (UTC+4)", 4),
    ("МСК+2 Челябинск (UTC+5)", 5),
    ("МСК+4 Новосибирск (UTC+7)", 7),
    ("МСК+7 Владивосток (UTC+10)", 10),
]

_ANTI_TOGGLES: List[tuple[str, str]] = [
    ("no_calls", "Без звонков (только чат)"),
    ("no_sales", "Без продаж"),
    ("strict_remote_only", "Строго удалёнка"),
    ("include_no_salary", "Показывать без ЗП"),
    ("no_experience_only", "Без опыта и портфолио"),
]

_QUALITY_PRESETS: List[tuple[str, int]] = [
    ("Все чистые (0+)", 0),
    ("Хорошие (35+)", 35),
    ("Только топ (65+)", 65),
]

_MAX_KEYWORDS = 20


def _is_admin(from_user) -> bool:
    return bool(from_user and settings.ADMIN_USER_ID and from_user.id == settings.ADMIN_USER_ID)


def _format_tz_msk(tz_offset_hours: int) -> str:
    diff = tz_offset_hours - 3
    if diff == 0:
        return "МСК+0"
    return f"МСК{diff:+d}"


def _build_admin_access_keyboard(user_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            "Одобрить",
            "check",
            callback_data=VacAccessCB(action="approve", user_id=user_id).pack(),
        ),
        btn(
            "Отклонить",
            "cross",
            callback_data=VacAccessCB(action="reject", user_id=user_id).pack(),
        ),
    )
    return builder.as_markup()


def _format_quiet_hours(start_hour: Optional[int], end_hour: Optional[int]) -> str:
    if start_hour is None or end_hour is None:
        return "выкл"
    return f"{start_hour:02d}:00–{end_hour:02d}:00"


def _format_approved_summary(user: VacUser, user_filter: Optional[VacUserFilter]) -> str:
    status_line = (
        f"{ico('check')} <b>Доступ к радару удалённых вакансий РФ активен</b>"
        if user.is_active
        else f"{ico('pause')} <b>Радар удалённых вакансий РФ на паузе</b>"
    )
    cats = (user_filter.categories if user_filter else []) or []
    cats_label = (
        ", ".join(html.escape(CATEGORY_LABELS_RU.get(c, c)) for c in cats)
        if cats
        else "Любые"
    )
    strict_remote = "строго удалёнка" if (not user_filter or user_filter.strict_remote_only) else "удалёнка/гибрид"
    no_calls = "без звонков" if (not user_filter or user_filter.no_calls) else "со звонками"
    no_sales = "без продаж" if (not user_filter or user_filter.no_sales) else "с продажами"
    no_exp_only = bool(user_filter and user_filter.no_experience_only)
    min_q = int(user_filter.min_quality_score) if user_filter else 0
    q_label = next((lbl for lbl, val in _QUALITY_PRESETS if val == min_q), f"{min_q}+")
    no_sal = "да" if (not user_filter or user_filter.include_no_salary) else "нет"
    min_sal = user_filter.min_salary_rub if user_filter else 0
    sal_label = f"от {min_sal:,} ₽".replace(",", " ") if min_sal > 0 else "Любая"
    tz_label = f"{_format_tz_msk(user.tz_offset_hours)} (UTC{user.tz_offset_hours:+d})"
    quiet_label = _format_quiet_hours(user.quiet_start_hour, user.quiet_end_hour)
    inc_cnt = len(user_filter.include_keywords) if user_filter else 0
    exc_cnt = len(user_filter.exclude_keywords) if user_filter else 0
    anti_parts = [strict_remote, no_calls, no_sales]
    if no_exp_only:
        anti_parts.append("только без опыта и портфолио")
    digest_label = "Вкл" if getattr(user, "digest_enabled", True) else "Выкл"
    return (
        f"{status_line}\n\n"
        f"<blockquote><b>Персональные фильтры:</b>\n"
        f"• Направления: {cats_label}\n"
        f"• Анти-фильтр: {', '.join(anti_parts)}\n"
        f"• Уровень отбора: {q_label}\n"
        f"• Мин. зарплата: {sal_label} (без ЗП: {no_sal})\n"
        f"• Часовой пояс: {tz_label} · Тихие часы: {quiet_label}\n"
        f"• Ключевые / стоп-слова: {inc_cnt} / {exc_cnt}\n"
        f"• Дайджест (18:00 МСК): {digest_label}</blockquote>"
    )


def _build_settings_main_keyboard(user: VacUser) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            "Направления",
            "folder",
            callback_data=VacSettingsCB(action="menu", value="cats").pack(),
        ),
        btn(
            "Анти-фильтр",
            "shield",
            callback_data=VacSettingsCB(action="menu", value="anti").pack(),
        ),
    )
    builder.row(
        btn(
            "Мин. ЗП",
            "money",
            callback_data=VacSettingsCB(action="menu", value="salary").pack(),
        ),
        btn(
            "Уровень отбора",
            "star",
            callback_data=VacSettingsCB(action="menu", value="quality").pack(),
        ),
    )
    builder.row(
        btn(
            "Часовой пояс",
            "clock",
            callback_data=VacSettingsCB(action="menu", value="tz").pack(),
        ),
        btn(
            "Ключевые слова",
            "tag",
            callback_data=VacSettingsCB(action="menu", value="kw").pack(),
        ),
    )
    builder.row(
        btn(
            "Свежие подходящие",
            "search",
            callback_data=VacSettingsCB(action="preview").pack(),
        )
    )
    builder.row(
        btn(
            "Пауза рассылки" if user.is_active else "Возобновить рассылку",
            "pause" if user.is_active else "play",
            callback_data=VacSettingsCB(action="toggle_active").pack(),
        )
    )
    digest_on = getattr(user, "digest_enabled", True)
    builder.row(
        btn(
            f"Дайджест (18:00 МСК): {'Вкл' if digest_on else 'Выкл'}",
            "bell",
            use_custom=False,
            callback_data=VacSettingsCB(action="toggle", value="digest").pack(),
        )
    )
    builder.row(
        btn(
            "Подписка / Тариф",
            "star",
            use_custom=False,
            callback_data=VacSettingsCB(action="menu", value="sub").pack(),
        )
    )
    builder.row(
        btn(
            "Сбросить к дефолту",
            "refresh",
            callback_data=VacSettingsCB(action="reset_defaults").pack(),
        )
    )
    return builder.as_markup()


def _build_categories_menu(user_filter: VacUserFilter) -> tuple[str, InlineKeyboardMarkup]:
    selected = set(user_filter.categories or [])
    text = (
        f"{ico('folder')} <b>Выбор направлений</b>\n\n"
        "Отметьте интересующие категории. Если ничего не выбрано — приходят все чистые удалённые вакансии."
    )
    builder = InlineKeyboardBuilder()
    row_btns: List[InlineKeyboardButton] = []
    for key in _CATEGORY_ORDER:
        icon_key = "check" if key in selected else "empty_box"
        label = CATEGORY_LABELS_RU.get(key, key)
        row_btns.append(
            btn(
                label,
                icon_key,
                callback_data=VacSettingsCB(action="toggle_cat", value=key).pack(),
            )
        )
        if len(row_btns) == 2:
            builder.row(*row_btns)
            row_btns = []
    if row_btns:
        builder.row(*row_btns)
    builder.row(
        btn(
            "Главное меню",
            "back",
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _build_anti_menu(user_filter: VacUserFilter) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"{ico('shield')} <b>Анти-фильтр вакансий</b>\n\n"
        "Настройте жёсткие ограничения для фильтрации звонков, продаж и офисных ролей."
    )
    builder = InlineKeyboardBuilder()
    for field_name, label in _ANTI_TOGGLES:
        enabled = bool(getattr(user_filter, field_name, False))
        icon_key = "check" if enabled else "empty_box"
        builder.row(
            btn(
                label,
                icon_key,
                callback_data=VacSettingsCB(action="toggle_anti", value=field_name).pack(),
            )
        )
    builder.row(
        btn(
            "Назад",
            "back",
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _build_salary_menu(user_filter: VacUserFilter) -> tuple[str, InlineKeyboardMarkup]:
    cur = user_filter.min_salary_rub
    cur_label = f"от {cur:,} ₽".replace(",", " ") if cur > 0 else "Любая"
    text = (
        f"{ico('money')} <b>Минимальная зарплата</b>\n\n"
        f"Текущий порог: <b>{cur_label}</b>"
    )
    builder = InlineKeyboardBuilder()
    row_btns: List[InlineKeyboardButton] = []
    for label, amount in _SALARY_PRESETS:
        row_btns.append(
            btn(
                label,
                "check" if cur == amount else None,
                callback_data=VacSettingsCB(action="set_salary", value=str(amount)).pack(),
            )
        )
        if len(row_btns) == 3:
            builder.row(*row_btns)
            row_btns = []
    if row_btns:
        builder.row(*row_btns)
    builder.row(
        btn(
            "Назад",
            "back",
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _build_tz_menu(user: VacUser) -> tuple[str, InlineKeyboardMarkup]:
    quiet_label = _format_quiet_hours(user.quiet_start_hour, user.quiet_end_hour)
    text = (
        f"{ico('clock')} <b>Часовой пояс и тихие часы</b>\n\n"
        f"• Текущий пояс: <b>{_format_tz_msk(user.tz_offset_hours)} (UTC{user.tz_offset_hours:+d})</b>\n"
        f"• Тихие часы: <b>{quiet_label}</b>\n\n"
        "В тихие часы уведомления откладываются и приходят утром."
    )
    builder = InlineKeyboardBuilder()
    for label, offset in _TZ_PRESETS:
        builder.row(
            btn(
                label,
                "check" if user.tz_offset_hours == offset else None,
                callback_data=VacSettingsCB(action="set_tz", value=str(offset)).pack(),
            )
        )
    builder.row(
        btn(
            f"Тихие часы: {quiet_label} (переключить)",
            "moon",
            callback_data=VacSettingsCB(action="cycle_quiet").pack(),
        )
    )
    builder.row(
        btn(
            "Назад",
            "back",
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _build_quality_menu(user_filter: VacUserFilter) -> tuple[str, InlineKeyboardMarkup]:
    cur = int(user_filter.min_quality_score)
    cur_label = next((lbl for lbl, val in _QUALITY_PRESETS if val == cur), f"{cur}+")
    text = (
        f"{ico('star')} <b>Уровень отбора вакансий</b>\n\n"
        f"Текущий порог качества: <b>{cur_label}</b>\n\n"
        "Скоринг оценивает обучение с нуля, фикс/оформление, график, ЗП и отсутствие «воды»."
    )
    builder = InlineKeyboardBuilder()
    for label, threshold in _QUALITY_PRESETS:
        builder.row(
            btn(
                label,
                "check" if cur == threshold else None,
                callback_data=VacSettingsCB(action="set_quality", value=str(threshold)).pack(),
            )
        )
    builder.row(
        btn(
            "Назад",
            "back",
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _build_keywords_menu(user_filter: VacUserFilter) -> tuple[str, InlineKeyboardMarkup]:
    inc = (
        ", ".join(f"<code>{html.escape(w)}</code>" for w in user_filter.include_keywords)
        if user_filter.include_keywords
        else "<i>не заданы</i>"
    )
    exc = (
        ", ".join(f"<code>{html.escape(w)}</code>" for w in user_filter.exclude_keywords)
        if user_filter.exclude_keywords
        else "<i>не заданы</i>"
    )
    text = (
        f"{ico('tag')} <b>Ключевые и стоп-слова</b>\n\n"
        f"• <b>Стоп-слова (exclude):</b> {exc}\n"
        f"• <b>Ключевые слова (include):</b> {inc}\n\n"
        "<i>Стоп-слова скрывают нежелательные вакансии, ключевые — добавляют совпадения по словам. "
        "Также доступны команды</i> <code>/vac_exclude</code> <i>и</i> <code>/vac_include</code>."
    )
    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            "Стоп-слова: задать",
            "ban",
            callback_data=VacSettingsCB(action="ask_kw", value="exclude").pack(),
        ),
        btn(
            "Очистить стоп",
            "trash",
            callback_data=VacSettingsCB(action="clear_kw", value="exclude").pack(),
        ),
    )
    builder.row(
        btn(
            "Ключевые: задать",
            "tag",
            callback_data=VacSettingsCB(action="ask_kw", value="include").pack(),
        ),
        btn(
            "Очистить ключи",
            "trash",
            callback_data=VacSettingsCB(action="clear_kw", value="include").pack(),
        ),
    )
    builder.row(
        btn(
            "Назад",
            "back",
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _build_subscription_menu(
    user: VacUser,
    preapproved_usernames: Optional[set[str]] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    now_utc = datetime.now(timezone.utc)
    preapproved = preapproved_usernames or set()
    norm_uname = normalize_username(user.username)
    is_admin = bool(
        (settings.ADMIN_USER_ID and user.telegram_id == settings.ADMIN_USER_ID)
        or (user.role or "").lower() == "admin"
    )
    is_whitelist = bool(
        is_admin
        or (user.plan or "").lower() == "whitelist"
        or (norm_uname and norm_uname in preapproved)
    )

    exp_utc: Optional[datetime] = None
    if user.plan_expires_at is not None:
        exp_utc = (
            user.plan_expires_at.replace(tzinfo=timezone.utc)
            if user.plan_expires_at.tzinfo is None
            else user.plan_expires_at.astimezone(timezone.utc)
        )
    is_pro_active = bool(
        (user.plan or "").lower() == "pro"
        and (exp_utc is None or exp_utc > now_utc)
    )

    free_limit = max(0, int(getattr(settings, "VACANCY_FREE_DAILY_LIMIT", 2)))
    pro_days = max(1, int(getattr(settings, "VACANCY_PRO_DAYS", 30)))
    pro_price = max(1, int(getattr(settings, "VACANCY_PRO_PRICE_XTR", 100)))

    if is_whitelist:
        status_line = "<b>VIP whitelist</b> (без ограничений)"
    elif is_pro_active:
        if exp_utc is not None:
            status_line = f"<b>Pro: активен до {exp_utc.strftime('%d.%m.%Y')}</b> (без ограничений)"
        else:
            status_line = "<b>Pro: активен</b> (без ограничений)"
    elif free_limit > 0:
        status_line = f"<b>Free: до {free_limit} вакансий/день</b>"
    else:
        status_line = "<b>Free: без ограничений</b>"

    text = (
        f"{ico('star', use_custom=False)} <b>Подписка / Тариф (/jobs)</b>\n\n"
        f"• Текущий статус: {status_line}\n"
        f"• Тариф Pro: безлимитная доставка проверенных удалённых вакансий в DM на <b>{pro_days} дн.</b>\n"
        f"• Стоимость: <b>{pro_price} Stars (XTR)</b>"
    )

    buy_label = (
        f"Продлить Pro ({pro_days} дн. · {pro_price} Stars)"
        if is_pro_active
        else f"Оформить Pro ({pro_days} дн. · {pro_price} Stars)"
    )

    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            buy_label,
            "star",
            use_custom=False,
            callback_data=VacSettingsCB(action="buy_pro").pack(),
        )
    )
    builder.row(
        btn(
            "Назад",
            "back",
            use_custom=False,
            callback_data=VacSettingsCB(action="menu", value="main").pack(),
        )
    )
    return text, builder.as_markup()


def _merge_keyword_list(existing: Sequence[str], added: Sequence[str]) -> List[str]:
    merged: List[str] = []
    seen = set()
    for word in (*existing, *added):
        norm = str(word or "").strip().lower().replace("ё", "е")
        if norm and norm not in seen:
            seen.add(norm)
            merged.append(norm[:64])
            if len(merged) >= _MAX_KEYWORDS:
                break
    return merged


def _parse_keyword_list(raw: str) -> Optional[List[str]]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if cleaned.lower() in ("clear", "очистить", "сброс", "-"):
        return []
    result: List[str] = []
    seen = set()
    for part in cleaned.split(","):
        word = part.strip().lower().replace("ё", "е")
        if word and word not in seen:
            seen.add(word)
            result.append(word[:64])
            if len(result) >= _MAX_KEYWORDS:
                break
    return result


def _build_full_name(from_user) -> str:
    if not from_user:
        return ""
    full_name = getattr(from_user, "full_name", None)
    if full_name:
        return str(full_name)
    parts = [getattr(from_user, "first_name", None), getattr(from_user, "last_name", None)]
    return " ".join(p for p in parts if p).strip()


@vacancies_router.message(Command("jobs", "vacancies", "vac_settings"))
async def handle_jobs(message: Message) -> None:
    storage = get_vacancy_storage()
    if not settings.VACANCY_MODULE_ENABLED or storage is None:
        await message.answer("⛔ Модуль удалённых вакансий временно выключен.")
        return

    if not message.from_user:
        return

    telegram_id = message.from_user.id
    username = message.from_user.username
    full_name = _build_full_name(message.from_user)

    decision = await evaluate_user_access(
        storage=storage,
        telegram_id=telegram_id,
        username=username,
        full_name=full_name,
        admin_user_id=settings.ADMIN_USER_ID,
    )

    if decision.access_status == "approved":
        await safe_answer(
            message,
            _format_approved_summary(decision.user, decision.user_filter),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_settings_main_keyboard(decision.user),
        )
        return

    if decision.access_status == "banned":
        await message.answer("⛔ Доступ к модулю вакансий ограничен.")
        return

    # Pending
    await message.answer(
        "🔒 Доступ к модулю вакансий сейчас по приглашению. Заявка отправлена администратору."
    )

    if decision.should_notify_admin and settings.ADMIN_USER_ID and message.bot:
        safe_name = html.escape(full_name or "Без имени")
        safe_username = (
            f"@{html.escape(decision.user.username)}"
            if decision.user.username
            else "нет"
        )
        admin_text = (
            "🆕 <b>Заявка на доступ к модулю вакансий</b>\n\n"
            f"• ID: <code>{telegram_id}</code>\n"
            f"• Username: {safe_username}\n"
            f"• Имя: {safe_name}"
        )
        try:
            await safe_send_message(
                message.bot,
                chat_id=settings.ADMIN_USER_ID,
                text=admin_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_access_keyboard(telegram_id),
            )
            await storage.mark_admin_notified(telegram_id)
        except Exception as e:
            logger.warning(f"[vacancies] Failed to notify admin about user {telegram_id}: {e}")


@vacancies_router.message(Command("grant"))
async def handle_grant(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    arg = (command.args or "").strip()
    if not arg:
        await message.answer("Использование: <code>/grant &lt;user_id | @username&gt;</code>", parse_mode=ParseMode.HTML)
        return

    token = arg.split()[0]
    if token.isdigit():
        target_id = int(token)
        existing = await storage.get_user(target_id)
        if existing is None:
            await storage.upsert_user(
                telegram_id=target_id,
                role="user",
                access_status="approved",
            )
        else:
            await storage.set_user_access(target_id, "approved")
        await storage.ensure_default_filter(target_id)

        dm_note = ""
        if message.bot:
            try:
                await message.bot.send_message(
                    chat_id=target_id,
                    text="✅ Вам открыт доступ к подбору удалённых вакансий! Нажмите /jobs",
                )
            except Exception as e:
                logger.warning(f"[vacancies] Could not send grant DM to {target_id}: {e}")
                dm_note = " (DM не доставлен — пользователь ещё не писал боту)"

        await message.answer(
            f"✅ Пользователю <code>{target_id}</code> выдан доступ к модулю вакансий.{dm_note}",
            parse_mode=ParseMode.HTML,
        )
        return

    norm = normalize_username(token)
    if not norm:
        await message.answer("Некорректный аргумент. Укажите числовой ID или @username.")
        return

    existing = await storage.get_user_by_username(norm)
    if existing is not None:
        await storage.set_user_access(existing.telegram_id, "approved")
        await storage.ensure_default_filter(existing.telegram_id)
        await storage.delete_invite(norm)
        if message.bot:
            try:
                await message.bot.send_message(
                    chat_id=existing.telegram_id,
                    text="✅ Вам открыт доступ к подбору удалённых вакансий! Нажмите /jobs",
                )
            except Exception as e:
                logger.warning(f"[vacancies] Could not send grant DM to {existing.telegram_id}: {e}")
        await message.answer(
            f"✅ Пользователь @{html.escape(norm)} (<code>{existing.telegram_id}</code>) одобрен.",
            parse_mode=ParseMode.HTML,
        )
        return

    await storage.add_invite(norm, granted_by=message.from_user.id)
    await message.answer(
        f"✅ Инвайт для @{html.escape(norm)} добавлен. Доступ активируется автоматически при нажатии /jobs.",
        parse_mode=ParseMode.HTML,
    )


@vacancies_router.message(Command("revoke"))
async def handle_revoke(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    arg = (command.args or "").strip()
    if not arg:
        await message.answer("Использование: <code>/revoke &lt;user_id | @username&gt;</code>", parse_mode=ParseMode.HTML)
        return

    token = arg.split()[0]
    if token.isdigit():
        target_id = int(token)
        existing = await storage.get_user(target_id)
        if existing is not None:
            await storage.set_user_access(target_id, "banned")
            if existing.username:
                await storage.delete_invite(existing.username)
        else:
            await storage.upsert_user(
                telegram_id=target_id,
                role="user",
                access_status="banned",
            )
        await message.answer(
            f"🚫 Доступ пользователя <code>{target_id}</code> отозван (banned).",
            parse_mode=ParseMode.HTML,
        )
        return

    norm = normalize_username(token)
    if not norm:
        await message.answer("Некорректный аргумент. Укажите числовой ID или @username.")
        return

    invite_deleted = await storage.delete_invite(norm)
    existing = await storage.get_user_by_username(norm)
    if existing is not None:
        await storage.set_user_access(existing.telegram_id, "banned")
        await message.answer(
            f"🚫 Доступ @{html.escape(norm)} (<code>{existing.telegram_id}</code>) отозван (banned).",
            parse_mode=ParseMode.HTML,
        )
        return

    if invite_deleted:
        await message.answer(
            f"🚫 Инвайт для @{html.escape(norm)} удалён.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await message.answer(
            f"ℹ️ Пользователь или инвайт @{html.escape(norm)} не найден.",
            parse_mode=ParseMode.HTML,
        )


@vacancies_router.message(Command("reg_mode"))
async def handle_reg_mode(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    arg = (command.args or "").strip().lower()
    if not arg:
        current = await storage.get_setting("registration_mode", "invite_only")
        await message.answer(
            f"⚙️ Текущий режим регистрации: <b>{html.escape(current)}</b>\n"
            "Изменить: <code>/reg_mode invite</code> или <code>/reg_mode open</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if arg in ("invite", "invite_only"):
        await storage.set_setting("registration_mode", "invite_only")
        await message.answer("✅ Режим регистрации установлен: <b>invite_only</b>.", parse_mode=ParseMode.HTML)
        return

    if arg == "open":
        await storage.set_setting("registration_mode", "open")
        await message.answer("✅ Режим регистрации установлен: <b>open</b>.", parse_mode=ParseMode.HTML)
        return

    await message.answer(
        "Неверный режим. Используйте <code>/reg_mode invite</code> или <code>/reg_mode open</code>.",
        parse_mode=ParseMode.HTML,
    )


@vacancies_router.message(Command("vac_users"))
async def handle_vac_users(message: Message) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    counts = await storage.count_users_by_status()
    invites = await storage.list_invites()
    users = await storage.list_users(limit=20)
    reg_mode = await storage.get_setting("registration_mode", "invite_only")

    lines = [
        "👥 <b>Пользователи модуля вакансий</b>",
        f"• Режим: <b>{html.escape(reg_mode)}</b>",
        f"• Approved: <b>{counts.get('approved', 0)}</b> | Pending: <b>{counts.get('pending', 0)}</b> | Banned: <b>{counts.get('banned', 0)}</b>",
        f"• Активных инвайтов: <b>{len(invites)}</b>",
    ]

    if users:
        lines.append("\n<b>Последние пользователи:</b>")
        for u in users:
            uname = f"@{html.escape(u.username)}" if u.username else "без username"
            fname = html.escape(u.full_name or "")
            name_part = f" ({fname})" if fname else ""
            lines.append(
                f"• <code>{u.telegram_id}</code> {uname}{name_part} — <b>{html.escape(u.access_status)}</b>"
            )

    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@vacancies_router.callback_query(VacAccessCB.filter())
async def handle_vac_access_callback(callback: CallbackQuery, callback_data: VacAccessCB) -> None:
    if not _is_admin(callback.from_user):
        await callback.answer("⛔ Недостаточно прав", show_alert=True)
        return

    storage = get_vacancy_storage()
    if storage is None:
        await callback.answer("⛔ Модуль вакансий выключен", show_alert=True)
        return

    target_id = callback_data.user_id
    existing = await storage.get_user(target_id)

    if callback_data.action == "approve":
        if existing is None:
            await storage.upsert_user(telegram_id=target_id, role="user", access_status="approved")
        else:
            await storage.set_user_access(target_id, "approved")
        await storage.ensure_default_filter(target_id)

        if callback.message:
            base_text = callback.message.html_text if hasattr(callback.message, "html_text") else (callback.message.text or "")
            await callback.message.edit_text(
                f"{base_text}\n\n✅ Одобрен",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )

        if callback.bot:
            try:
                await callback.bot.send_message(
                    chat_id=target_id,
                    text="✅ Вам открыт доступ к подбору удалённых вакансий! Нажмите /jobs",
                )
            except Exception as e:
                logger.warning(f"[vacancies] Could not send approve DM to {target_id}: {e}")

        await callback.answer("Одобрен")
        return

    if callback_data.action == "reject":
        if existing is None:
            await storage.upsert_user(telegram_id=target_id, role="user", access_status="banned")
        else:
            await storage.set_user_access(target_id, "banned")

        if callback.message:
            base_text = callback.message.html_text if hasattr(callback.message, "html_text") else (callback.message.text or "")
            await callback.message.edit_text(
                f"{base_text}\n\n❌ Отклонён",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )

        await callback.answer("Отклонён")
        return

    await callback.answer("Неизвестное действие", show_alert=True)


def _format_salary_label(v: NormalizedVacancy) -> str:
    if v.salary_from is None and v.salary_to is None:
        return ""
    cur_map = {"RUR": "₽", "RUB": "₽", "USD": "$", "EUR": "€"}
    cur = cur_map.get((v.currency or "RUR").upper(), html.escape(v.currency or "₽"))
    if v.salary_from is not None and v.salary_to is not None:
        if v.salary_from == v.salary_to:
            return f"{v.salary_from:,} {cur}".replace(",", " ")
        return f"{v.salary_from:,}–{v.salary_to:,} {cur}".replace(",", " ")
    if v.salary_from is not None:
        return f"от {v.salary_from:,} {cur}".replace(",", " ")
    return f"до {v.salary_to:,} {cur}".replace(",", " ")


_VERDICT_BADGES: Dict[str, str] = {
    "clean": "✅ clean",
    "suspect": "⚠️ suspect",
    "rejected": "🚫 rejected",
}


def _format_antifraud_badge_line(v: NormalizedVacancy) -> str:
    badge = _VERDICT_BADGES.get(v.bait_verdict, html.escape(v.bait_verdict or "raw"))
    reasons_part = ""
    if v.bait_reasons:
        safe_reasons = ", ".join(html.escape(r) for r in v.bait_reasons[:3])
        reasons_part = f": <code>{safe_reasons}</code>"
    flags = []
    if v.has_calls:
        flags.append("📞")
    if v.has_sales:
        flags.append("💼")
    if v.is_courier_or_field:
        flags.append("🚚")
    flags_part = f" {''.join(flags)}" if flags else ""
    return f"🛡 {badge} ({v.bait_score}){reasons_part}{flags_part}"


_SOURCE_LABELS: Dict[str, str] = {
    "hh": "HH",
    "tg": "TG",
    "habr": "Habr",
}


def _format_peek_card(v: NormalizedVacancy, idx: int) -> str:
    src_label = _SOURCE_LABELS.get(v.source, (v.source or "?").upper())
    safe_title = html.escape(v.title or "Без названия")
    safe_emp = html.escape(v.employer_name or "Не указан")
    safe_url = html.escape(v.url or "", quote=True)
    salary_str = _format_salary_label(v)
    wf_str = ", ".join(html.escape(w) for w in v.work_format_ids) if v.work_format_ids else ""
    tags_str = " ".join(f"#{html.escape(c)}" for c in (v.categories or ["other"]))

    lines = [f"<b>{idx}. [{src_label}] {safe_title}</b>", f"🏢 {safe_emp}"]
    if salary_str:
        lines.append(f"💰 {salary_str}")
    if wf_str:
        lines.append(f"🧭 Формат: <code>{wf_str}</code>")
    lines.append(_format_antifraud_badge_line(v))
    lines.append(f"🏷 {tags_str}")
    if safe_url:
        lines.append(f'🔗 <a href="{safe_url}">Открыть вакансию</a>')
    return "\n".join(lines)


@vacancies_router.message(Command("ban_employer"))
async def handle_ban_employer(message: Message, command: Optional[CommandObject] = None) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    raw = ((command.args if command else None) or "").strip()
    if not raw:
        await message.answer(
            "Использование: <code>/ban_employer &lt;employer_id&gt; [причина]</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    parts = raw.split(maxsplit=1)
    employer_id = parts[0].strip()
    reason = parts[1].strip() if len(parts) > 1 else ""
    await storage.add_blocklist_rule(
        rule_type="employer_id",
        pattern=employer_id,
        reason=reason,
        added_by=message.from_user.id if message.from_user else None,
    )
    reason_note = f" ({html.escape(reason)})" if reason else ""
    await message.answer(
        f"🚫 Работодатель <code>{html.escape(employer_id)}</code> добавлен в блок-лист{reason_note}.",
        parse_mode=ParseMode.HTML,
    )


@vacancies_router.message(Command("ban_pattern"))
async def handle_ban_pattern(message: Message, command: Optional[CommandObject] = None) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    raw = ((command.args if command else None) or "").strip()
    parts = raw.split(maxsplit=1) if raw else []
    if len(parts) < 2:
        await message.answer(
            "Использование: <code>/ban_pattern &lt;employer_regex|text_regex|tg_channel&gt; &lt;pattern&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    rule_type = parts[0].strip().lower()
    pattern = parts[1].strip()
    if rule_type not in ("employer_regex", "text_regex", "tg_channel"):
        await message.answer(
            "Неверный тип правила. Допустимы: <code>employer_regex</code>, <code>text_regex</code>, <code>tg_channel</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if rule_type in ("employer_regex", "text_regex"):
        try:
            re.compile(pattern)
        except re.error as e:
            await message.answer(
                f"❌ Ошибка синтаксиса regex: <code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
    else:
        pattern = pattern.lstrip("@").lower()
        if not pattern:
            await message.answer("❌ Укажите корректное имя Telegram-канала.")
            return

    await storage.add_blocklist_rule(
        rule_type=rule_type,
        pattern=pattern,
        added_by=message.from_user.id if message.from_user else None,
    )
    await message.answer(
        f"🚫 Правило <code>{html.escape(rule_type)}</code> добавлено: <code>{html.escape(pattern)}</code>",
        parse_mode=ParseMode.HTML,
    )


@vacancies_router.message(Command("unban_rule"))
async def handle_unban_rule(message: Message, command: Optional[CommandObject] = None) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    raw = ((command.args if command else None) or "").strip()
    parts = raw.split(maxsplit=1) if raw else []
    if len(parts) < 2:
        await message.answer(
            "Использование: <code>/unban_rule &lt;rule_type&gt; &lt;pattern&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    rule_type = parts[0].strip().lower()
    pattern = parts[1].strip()
    if rule_type == "tg_channel":
        pattern = pattern.lstrip("@").lower()

    removed = await storage.remove_blocklist_rule(rule_type, pattern)
    if removed:
        await message.answer(
            f"✅ Правило <code>{html.escape(rule_type)}</code>: <code>{html.escape(pattern)}</code> удалено.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await message.answer(
            f"ℹ️ Правило <code>{html.escape(rule_type)}</code>: <code>{html.escape(pattern)}</code> не найдено.",
            parse_mode=ParseMode.HTML,
        )


@vacancies_router.message(Command("blocklist"))
async def handle_blocklist(message: Message) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    rules = await storage.list_blocklist_rules()
    if not rules:
        await message.answer("📋 Глобальный блок-лист пуст.")
        return

    shown = rules[:30]
    lines = [f"🚫 <b>Глобальный блок-лист ({len(rules)})</b>"]
    for idx, r in enumerate(shown, start=1):
        reason_part = f" — {html.escape(r.reason)}" if r.reason else ""
        lines.append(
            f"{idx}. <b>{html.escape(r.rule_type)}</b>: <code>{html.escape(r.pattern)}</code>{reason_part}"
        )
    if len(rules) > 30:
        lines.append(f"\n<i>… и ещё {len(rules) - 30} правил</i>")

    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@vacancies_router.message(Command("test_antifraud"))
async def handle_test_antifraud(message: Message, command: Optional[CommandObject] = None) -> None:
    if not _is_admin(message.from_user):
        return

    raw = ((command.args if command else None) or "").strip()
    if not raw:
        await message.answer(
            "Использование: <code>/test_antifraud &lt;заголовок&gt; | &lt;описание&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if "|" in raw:
        title_part, desc_part = raw.split("|", 1)
        title = title_part.strip()
        desc = desc_part.strip()
    else:
        title = ""
        desc = raw

    vac = NormalizedVacancy(
        source="manual",
        external_id="test_antifraud",
        content_hash=compute_vacancy_content_hash(None, title, desc),
        title=title,
        description_clean=desc,
    )

    storage = get_vacancy_storage()
    llm_configured = bool(settings.LLM_API_KEY and settings.LLM_BASE_URL and settings.LLM_MODEL)
    analysis: BaitAnalysis
    if llm_configured:
        async with httpx.AsyncClient(timeout=15.0) as client:
            analysis = await evaluate_vacancy_antifraud(
                vacancy=vac,
                storage=storage,
                client=client,
                llm_api_key=settings.LLM_API_KEY,
                llm_base_url=settings.LLM_BASE_URL,
                llm_model=settings.LLM_MODEL,
                use_llm=True,
            )
    else:
        analysis = await evaluate_vacancy_antifraud(
            vacancy=vac,
            storage=storage,
            use_llm=False,
        )

    badge = _VERDICT_BADGES.get(analysis.bait_verdict, html.escape(analysis.bait_verdict))
    flags_line = (
        f"📞 звонки: {'да' if analysis.has_calls else 'нет'} | "
        f"💼 продажи: {'да' if analysis.has_sales else 'нет'} | "
        f"🚚 разъезды/курьер: {'да' if analysis.is_courier_or_field else 'нет'}"
    )
    reasons_text = (
        ", ".join(f"<code>{html.escape(r)}</code>" for r in analysis.bait_reasons)
        if analysis.bait_reasons
        else "<i>нет</i>"
    )

    lines = [
        "🛡 <b>Разбор «Анти-развод»</b>",
        f"• Вердикт: <b>{badge}</b>",
        f"• Bait score: <b>{analysis.bait_score}</b> / 100",
        f"• Флаги: {flags_line}",
        f"• LLM проверен: <b>{'да' if analysis.llm_checked else 'нет'}</b>",
        f"• Причины: {reasons_text}",
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


def _format_preview_list(vacancies: List[NormalizedVacancy]) -> str:
    lines = [f"{ico('search')} <b>Свежие подходящие вакансии ({len(vacancies)})</b>"]
    for idx, v in enumerate(vacancies, start=1):
        src_label = _SOURCE_LABELS.get(v.source, (v.source or "?").upper())
        safe_title = html.escape(v.title or "Без названия")
        safe_emp = html.escape(v.employer_name or "Не указан")
        safe_url = html.escape(v.url or "", quote=True)
        salary_str = _format_salary_label(v)
        parts = [f"\n<b>{idx}. [{src_label}] {safe_title}</b>", f"{ico('company')} {safe_emp}"]
        if salary_str:
            parts.append(f"{ico('money')} {salary_str}")
        if safe_url:
            parts.append(f'{ico("link")} <a href="{safe_url}">Открыть вакансию</a>')
        lines.append("\n".join(parts))
    return "\n".join(lines)


async def _build_peek_vacancies_text(mode: str = "all") -> str:
    hh_stats: Dict[str, Any] = {}
    habr_stats: Dict[str, Any] = {}
    tg_stats: Dict[str, Any] = {}
    summary_lines: List[str] = [f"{ico('search')} <b>Предпросмотр вакансий (live)</b>"]
    collected: List[NormalizedVacancy] = []

    hh_is_mocked = fetch_hh_remote_vacancies is not _ORIG_FETCH_HH
    habr_is_mocked = fetch_habr_remote_vacancies is not _ORIG_FETCH_HABR
    has_hh_token = bool((settings.HH_ACCESS_TOKEN or "").strip())

    async with httpx.AsyncClient(timeout=15.0) as client:
        if mode == "hh" or (mode == "all" and (has_hh_token or hh_is_mocked)):
            hh_items = await fetch_hh_remote_vacancies(
                client=client,
                user_agent=settings.HH_USER_AGENT,
                access_token=settings.HH_ACCESS_TOKEN,
                per_page=15,
                max_details=5,
                detail_delay_sec=0.2,
                stats_out=hh_stats,
            )
            collected.extend(hh_items)
            hh_line = (
                f"• HH: raw {hh_stats.get('raw_count', 0)} → "
                f"fetched {hh_stats.get('fetched_count', 0)} "
                f"(fallbacks {hh_stats.get('detail_fallbacks', 0)})"
            )
            if hh_stats.get("errors"):
                hh_line += f" | err: {html.escape('; '.join(str(e) for e in hh_stats['errors'][:2]))}"
            summary_lines.append(hh_line)
        elif mode == "all":
            summary_lines.append("• HH: skipped (no token)")

        if mode == "habr" or (mode == "all" and (not hh_is_mocked or habr_is_mocked)):
            habr_items = await fetch_habr_remote_vacancies(
                client=client,
                limit=10,
                stats_out=habr_stats,
            )
            collected.extend(habr_items)
            habr_line = (
                f"• Habr: raw {habr_stats.get('raw_count', 0)} → "
                f"fetched {habr_stats.get('fetched_count', 0)}"
            )
            if habr_stats.get("errors"):
                habr_line += f" | err: {html.escape('; '.join(str(e) for e in habr_stats['errors'][:2]))}"
            summary_lines.append(habr_line)

        if mode in ("tg", "all"):
            tg_channels = [
                c.strip().lstrip("@")
                for c in (settings.VACANCY_TG_CHANNELS or "").split(",")
                if c.strip().lstrip("@")
            ]
            if not tg_channels:
                summary_lines.append("• TG: каналы не заданы")
            else:
                tg_items = await fetch_tg_job_channels(
                    client=client,
                    channels=tg_channels,
                    stats_out=tg_stats,
                )
                collected.extend(tg_items)
                tg_line = (
                    f"• TG: raw {tg_stats.get('raw_count', 0)} → "
                    f"fetched {tg_stats.get('fetched_count', 0)}"
                )
                if tg_stats.get("errors"):
                    tg_line += f" | err: {html.escape('; '.join(str(e) for e in tg_stats['errors'][:2]))}"
                summary_lines.append(tg_line)

    storage = get_vacancy_storage()
    verdict_counts = {"clean": 0, "suspect": 0, "rejected": 0}
    for v in collected:
        analysis = await evaluate_vacancy_antifraud(v, storage=storage, use_llm=False)
        verdict_counts[analysis.bait_verdict] = verdict_counts.get(analysis.bait_verdict, 0) + 1

    if collected:
        summary_lines.append(
            f"• Анти-развод: ✅ clean {verdict_counts['clean']} | "
            f"⚠️ suspect {verdict_counts['suspect']} | "
            f"🚫 rejected {verdict_counts['rejected']}"
        )

    cards = [_format_peek_card(v, i) for i, v in enumerate(collected[:5], start=1)]
    body = "\n".join(summary_lines)
    if cards:
        body += "\n\n" + "\n\n".join(cards)
    else:
        body += "\n\n<i>Свежих вакансий не найдено.</i>"
    return body


@vacancies_router.message(Command("peek_vacancies"))
async def handle_peek_vacancies(message: Message, command: Optional[CommandObject] = None) -> None:
    if not _is_admin(message.from_user):
        return

    mode = ((command.args if command else None) or "all").strip().lower()
    if mode not in ("hh", "tg", "habr", "all"):
        await message.answer(
            "Использование: <code>/peek_vacancies [hh|tg|habr|all]</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    body = await _build_peek_vacancies_text(mode)
    await safe_answer(message, body, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@vacancies_router.callback_query(VacSettingsCB.filter())
async def handle_vac_settings_callback(callback: CallbackQuery, callback_data: VacSettingsCB) -> None:
    if callback_data.action == "noop":
        await callback.answer("Жалоба уже отправлена")
        return

    storage = get_vacancy_storage()
    if not settings.VACANCY_MODULE_ENABLED or storage is None:
        await callback.answer("⛔ Модуль вакансий выключен", show_alert=True)
        return

    if not callback.from_user:
        return

    user_id = callback.from_user.id
    _JOBS_PENDING_INPUT.pop(user_id, None)
    user = await storage.get_user(user_id)
    if user is None or user.access_status != "approved":
        await callback.answer("🔒 Нет доступа к настройкам вакансий", show_alert=True)
        return

    user_filter = await storage.ensure_default_filter(user_id)
    action = callback_data.action
    val = callback_data.value

    text: str
    kb: InlineKeyboardMarkup

    if action == "preview":
        recent = await storage.list_recent_vacancies(limit=50)
        matched = [v for v in recent if match_vacancy_for_user(v, user, user_filter)][:3]
        preview_kb = InlineKeyboardBuilder()
        preview_kb.row(
            btn(
                "Главное меню",
                "back",
                callback_data=VacSettingsCB(action="menu", value="main").pack(),
            )
        )
        preview_text = (
            _format_preview_list(matched)
            if matched
            else f"{ico('search')} <b>Свежие подходящие</b>\n\nЗа последнее время подходящих чистых вакансий пока нет — проверь фильтры или дождись следующего цикла."
        )
        if callback.message:
            await safe_edit_text(
                callback.message,
                preview_text,
                parse_mode=ParseMode.HTML,
                reply_markup=preview_kb.as_markup(),
                disable_web_page_preview=True,
            )
        await callback.answer()
        return

    if action == "reset_defaults":
        user_filter = await storage.update_user_filter(user_id, **DEFAULT_USER_FILTER_VALUES)
        text = _format_approved_summary(user, user_filter)
        kb = _build_settings_main_keyboard(user)
        if callback.message:
            await safe_edit_text(
                callback.message,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        await callback.answer("Профиль сброшен к дефолту")
        return

    if action == "buy_pro":
        pro_days = max(1, int(getattr(settings, "VACANCY_PRO_DAYS", 30)))
        pro_price = max(1, int(getattr(settings, "VACANCY_PRO_PRICE_XTR", 100)))
        invoice_payload = f"vac_pro:{user_id}:{int(time.time())}"
        if callback.message:
            await callback.message.answer_invoice(
                title=f"Вакансии Pro ({pro_days} дн.)",
                description=(
                    f"Безлимитная доставка проверенных удалённых вакансий РФ в DM на {pro_days} дней."
                ),
                payload=invoice_payload,
                currency="XTR",
                prices=[LabeledPrice(label=f"Pro на {pro_days} дн.", amount=pro_price)],
                provider_token="",
            )
        await callback.answer()
        return

    if action == "toggle_active":
        updated = await storage.update_user_settings(user_id, is_active=not user.is_active)
        user = updated or user
        text = _format_approved_summary(user, user_filter)
        kb = _build_settings_main_keyboard(user)
    elif action == "toggle" and val == "digest":
        updated = await storage.update_user_settings(
            user_id, digest_enabled=not getattr(user, "digest_enabled", True)
        )
        user = updated or user
        text = _format_approved_summary(user, user_filter)
        kb = _build_settings_main_keyboard(user)
    elif action == "menu":
        if val == "cats":
            text, kb = _build_categories_menu(user_filter)
        elif val == "anti":
            text, kb = _build_anti_menu(user_filter)
        elif val == "salary":
            text, kb = _build_salary_menu(user_filter)
        elif val == "quality":
            text, kb = _build_quality_menu(user_filter)
        elif val == "tz":
            text, kb = _build_tz_menu(user)
        elif val == "kw":
            text, kb = _build_keywords_menu(user_filter)
        elif val == "sub":
            preapproved = set(await storage.list_preapproved_usernames())
            text, kb = _build_subscription_menu(user, preapproved)
        else:
            text = _format_approved_summary(user, user_filter)
            kb = _build_settings_main_keyboard(user)
    elif action == "toggle_cat" and val in CATEGORY_LABELS_RU:
        cats = list(user_filter.categories or [])
        if val in cats:
            cats.remove(val)
        else:
            cats.append(val)
        user_filter = await storage.update_user_filter(user_id, categories=cats)
        text, kb = _build_categories_menu(user_filter)
    elif action == "toggle_anti" and val in (
        "no_calls",
        "no_sales",
        "strict_remote_only",
        "include_no_salary",
        "no_experience_only",
    ):
        new_val = not bool(getattr(user_filter, val, False))
        user_filter = await storage.update_user_filter(user_id, **{val: new_val})
        text, kb = _build_anti_menu(user_filter)
    elif action == "set_salary" and val.isdigit():
        user_filter = await storage.update_user_filter(user_id, min_salary_rub=int(val))
        text, kb = _build_salary_menu(user_filter)
    elif action == "set_quality" and val.isdigit():
        user_filter = await storage.update_user_filter(user_id, min_quality_score=int(val))
        text, kb = _build_quality_menu(user_filter)
    elif action == "set_tz":
        try:
            offset = int(val)
        except ValueError:
            await callback.answer("Неверный часовой пояс", show_alert=True)
            return
        updated = await storage.update_user_settings(user_id, tz_offset_hours=offset)
        user = updated or user
        text, kb = _build_tz_menu(user)
    elif action == "cycle_quiet":
        cur_pair = (user.quiet_start_hour, user.quiet_end_hour)
        if cur_pair == (23, 8):
            next_start, next_end = 22, 7
        elif cur_pair == (22, 7):
            next_start, next_end = None, None
        else:
            next_start, next_end = 23, 8
        updated = await storage.update_user_settings(
            user_id,
            quiet_start_hour=next_start,
            quiet_end_hour=next_end,
        )
        user = updated or user
        text, kb = _build_tz_menu(user)
    elif action == "ask_kw" and val in ("exclude", "include"):
        _JOBS_PENDING_INPUT[user_id] = {"mode": val}
        is_exc = val == "exclude"
        cur_words = user_filter.exclude_keywords if is_exc else user_filter.include_keywords
        cur_str = (
            ", ".join(f"<code>{html.escape(w)}</code>" for w in cur_words)
            if cur_words
            else "<i>не заданы</i>"
        )
        title_str = "Стоп-слова (exclude)" if is_exc else "Ключевые слова (include)"
        example_str = "банк, обзвон, микрозайм" if is_exc else "чат, поддержка, модератор"
        prompt_text = (
            f"{ico('tag')} <b>{title_str}</b>\n\n"
            f"Текущие: {cur_str}\n\n"
            f"Отправьте следующим сообщением слова или фразы через запятую "
            f"(до {_MAX_KEYWORDS} фраз / {_MAX_KEYWORDS_INPUT_CHARS} символов), "
            f"например: <code>{example_str}</code>.\n"
            "Новые слова будут добавлены к текущему списку (или отправьте <code>очистить</code>)."
        )
        cancel_kb = InlineKeyboardBuilder()
        cancel_kb.row(
            btn(
                "Отмена",
                "back",
                callback_data=VacSettingsCB(action="menu", value="kw").pack(),
            )
        )
        if callback.message:
            await safe_edit_text(
                callback.message,
                prompt_text,
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb.as_markup(),
            )
        await callback.answer()
        return
    elif action == "clear_kw" and val in ("exclude", "include"):
        if val == "exclude":
            user_filter = await storage.update_user_filter(user_id, exclude_keywords=[])
            toast = "Стоп-слова очищены"
        else:
            user_filter = await storage.update_user_filter(user_id, include_keywords=[])
            toast = "Ключевые слова очищены"
        text, kb = _build_keywords_menu(user_filter)
        if callback.message:
            await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        await callback.answer(toast)
        return
    else:
        await callback.answer("Неизвестное действие", show_alert=True)
        return

    if callback.message:
        await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
    await callback.answer()


@vacancies_router.message(Command("vac_include"))
async def handle_vac_include(message: Message, command: Optional[CommandObject] = None) -> None:
    storage = get_vacancy_storage()
    if not settings.VACANCY_MODULE_ENABLED or storage is None:
        await message.answer("⛔ Модуль удалённых вакансий временно выключен.")
        return
    if not message.from_user:
        return
    user = await storage.get_user(message.from_user.id)
    if user is None or user.access_status != "approved":
        await message.answer("🔒 Нет доступа к модулю вакансий. Нажмите /jobs.")
        return

    raw = (command.args if command else None) or ""
    words = _parse_keyword_list(raw)
    if words is None:
        await message.answer(
            "Использование: <code>/vac_include слово1, слово2</code> или <code>/vac_include clear</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await storage.update_user_filter(message.from_user.id, include_keywords=words)
    if not words:
        await message.answer("✅ Список ключевых слов (include) очищен.")
    else:
        joined = ", ".join(f"<code>{html.escape(w)}</code>" for w in words)
        await message.answer(
            f"✅ Ключевые слова обновлены ({len(words)}): {joined}",
            parse_mode=ParseMode.HTML,
        )


@vacancies_router.message(Command("vac_exclude"))
async def handle_vac_exclude(message: Message, command: Optional[CommandObject] = None) -> None:
    storage = get_vacancy_storage()
    if not settings.VACANCY_MODULE_ENABLED or storage is None:
        await message.answer("⛔ Модуль удалённых вакансий временно выключен.")
        return
    if not message.from_user:
        return
    user = await storage.get_user(message.from_user.id)
    if user is None or user.access_status != "approved":
        await message.answer("🔒 Нет доступа к модулю вакансий. Нажмите /jobs.")
        return

    raw = (command.args if command else None) or ""
    words = _parse_keyword_list(raw)
    if words is None:
        await message.answer(
            "Использование: <code>/vac_exclude слово1, слово2</code> или <code>/vac_exclude clear</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await storage.update_user_filter(message.from_user.id, exclude_keywords=words)
    if not words:
        await message.answer("✅ Список стоп-слов (exclude) очищен.")
    else:
        joined = ", ".join(f"<code>{html.escape(w)}</code>" for w in words)
        await message.answer(
            f"✅ Стоп-слова обновлены ({len(words)}): {joined}",
            parse_mode=ParseMode.HTML,
        )


@vacancies_router.message(
    F.from_user.func(lambda u: bool(u and u.id in _JOBS_PENDING_INPUT))
    & F.text
    & ~F.text.startswith("/")
)
async def handle_jobs_keywords_input(message: Message) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    state = _JOBS_PENDING_INPUT.pop(user_id, None)
    if not state:
        return

    storage = get_vacancy_storage()
    if not settings.VACANCY_MODULE_ENABLED or storage is None:
        await message.answer("⛔ Модуль удалённых вакансий временно выключен.")
        return

    user = await storage.get_user(user_id)
    if user is None or user.access_status != "approved":
        await message.answer("🔒 Нет доступа к модулю вакансий. Нажмите /jobs.")
        return

    mode = state.get("mode")
    raw_text = (message.text or "").strip()
    if len(raw_text) > _MAX_KEYWORDS_INPUT_CHARS:
        raw_text = raw_text[:_MAX_KEYWORDS_INPUT_CHARS]

    parsed = _parse_keyword_list(raw_text)
    user_filter = await storage.ensure_default_filter(user_id)
    if parsed is None:
        menu_text, menu_kb = _build_keywords_menu(user_filter)
        await safe_answer(
            message,
            f"{ico('cross')} Пустой ввод. Изменения не применены.\n\n" + menu_text,
            parse_mode=ParseMode.HTML,
            reply_markup=menu_kb,
        )
        return

    if mode == "exclude":
        updated_words = [] if not parsed else _merge_keyword_list(user_filter.exclude_keywords, parsed)
        user_filter = await storage.update_user_filter(user_id, exclude_keywords=updated_words)
        notice = (
            f"{ico('check')} Стоп-слова очищены.\n\n"
            if not updated_words
            else f"{ico('check')} Стоп-слова обновлены ({len(updated_words)}/{_MAX_KEYWORDS}).\n\n"
        )
    else:
        updated_words = [] if not parsed else _merge_keyword_list(user_filter.include_keywords, parsed)
        user_filter = await storage.update_user_filter(user_id, include_keywords=updated_words)
        notice = (
            f"{ico('check')} Ключевые слова очищены.\n\n"
            if not updated_words
            else f"{ico('check')} Ключевые слова обновлены ({len(updated_words)}/{_MAX_KEYWORDS}).\n\n"
        )

    menu_text, menu_kb = _build_keywords_menu(user_filter)
    await safe_answer(
        message,
        notice + menu_text,
        parse_mode=ParseMode.HTML,
        reply_markup=menu_kb,
    )


@vacancies_router.callback_query(VacCardCB.filter())
async def handle_vac_card_callback(callback: CallbackQuery, callback_data: VacCardCB) -> None:
    storage = get_vacancy_storage()
    if storage is None:
        await callback.answer("⛔ Модуль вакансий выключен", show_alert=True)
        return
    if not callback.from_user:
        return

    vacancy = await storage.get_vacancy_by_id(callback_data.vacancy_id)
    if vacancy is None:
        await callback.answer("Вакансия устарела", show_alert=True)
        return

    can_mute = can_mute_employer(vacancy)

    if callback_data.action == "expand":
        if callback.message:
            await safe_edit_text(
                callback.message,
                build_vacancy_dm_text(vacancy, expanded=True),
                reply_markup=build_vacancy_dm_keyboard(
                    delivery_id=callback_data.delivery_id,
                    vacancy_id=callback_data.vacancy_id,
                    url=vacancy.url,
                    expanded=True,
                    can_mute_employer=can_mute,
                ),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        await callback.answer()
        return

    if callback_data.action == "collapse":
        if callback.message:
            await safe_edit_text(
                callback.message,
                build_vacancy_dm_text(vacancy, expanded=False),
                reply_markup=build_vacancy_dm_keyboard(
                    delivery_id=callback_data.delivery_id,
                    vacancy_id=callback_data.vacancy_id,
                    url=vacancy.url,
                    expanded=False,
                    can_mute_employer=can_mute,
                ),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        await callback.answer()
        return

    if callback_data.action == "mute_emp":
        emp = (vacancy.employer_name or "").strip()
        if not can_mute or not emp:
            await callback.answer("Компания не указана", show_alert=False)
            return
        emp_kw = emp.lower().replace("ё", "е")[:64]
        user_filter = await storage.ensure_default_filter(callback.from_user.id)
        existing_exc = list(user_filter.exclude_keywords or [])
        if emp_kw not in {w.lower().replace("ё", "е") for w in existing_exc}:
            existing_exc.append(emp_kw)
            await storage.update_user_filter(
                callback.from_user.id,
                exclude_keywords=existing_exc,
            )
        await callback.answer("Вакансии от этой компании больше не придут", show_alert=False)
        return

    await callback.answer("Неизвестное действие", show_alert=True)


@vacancies_router.callback_query(VacReportCB.filter())
async def handle_vac_report_callback(callback: CallbackQuery, callback_data: VacReportCB) -> None:
    storage = get_vacancy_storage()
    if storage is None:
        await callback.answer("⛔ Модуль вакансий выключен", show_alert=True)
        return
    if not callback.from_user:
        return

    delivery = await storage.set_delivery_feedback(
        delivery_id=callback_data.delivery_id,
        user_id=callback.from_user.id,
        feedback="report_scam",
    )
    if delivery is None:
        await callback.answer("Доставка не найдена", show_alert=True)
        return

    # Update user's card keyboard: keep URL, replace report button with confirmation
    if callback.message:
        builder = InlineKeyboardBuilder()
        btns: List[InlineKeyboardButton] = []
        if delivery.vacancy.url:
            btns.append(btn("Открыть вакансию", "link", url=delivery.vacancy.url))
        btns.append(
            btn(
                "Жалоба отправлена",
                "check",
                callback_data=VacSettingsCB(action="noop").pack(),
            )
        )
        builder.row(*btns)
        try:
            await safe_edit_reply_markup(callback.message, reply_markup=builder.as_markup())
        except Exception as exc:
            logger.debug(f"[vacancies] Could not edit report keyboard: {exc}")

    # Notify admin with moderation buttons
    if settings.ADMIN_USER_ID and callback.bot:
        v = delivery.vacancy
        reporter_uname = (
            f"@{html.escape(callback.from_user.username)}"
            if getattr(callback.from_user, "username", None)
            else f"ID <code>{callback.from_user.id}</code>"
        )
        safe_title = html.escape(v.title or "Без названия")
        safe_emp = html.escape(v.employer_name or "Не указан")
        safe_emp_id = html.escape(v.employer_id or "—")
        safe_url = html.escape(v.url or "", quote=True)
        url_line = f'• Ссылка: <a href="{safe_url}">Открыть</a>' if safe_url else "• Ссылка: —"

        admin_text = (
            f"{ico('flag')} <b>Жалоба на вакансию (звонки / развод)</b>\n\n"
            f"• Заголовок: <b>{safe_title}</b>\n"
            f"• Работодатель: {safe_emp} (<code>{safe_emp_id}</code>)\n"
            f"{url_line}\n"
            f"• Пожаловался: {reporter_uname} (<code>{callback.from_user.id}</code>)"
        )
        mod_kb = InlineKeyboardBuilder()
        mod_kb.row(
            btn(
                "Забанить работодателя",
                "ban",
                callback_data=VacAdminModCB(action="ban_emp", vacancy_id=delivery.vacancy_id).pack(),
            ),
            btn(
                "Ложная тревога",
                "check",
                callback_data=VacAdminModCB(action="false_pos", vacancy_id=delivery.vacancy_id).pack(),
            ),
        )
        try:
            await safe_send_message(
                callback.bot,
                chat_id=settings.ADMIN_USER_ID,
                text=admin_text,
                parse_mode=ParseMode.HTML,
                reply_markup=mod_kb.as_markup(),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning(f"[vacancies] Failed to notify admin about report: {exc}")

    await callback.answer("Жалоба отправлена администратору")


@vacancies_router.callback_query(VacAdminModCB.filter())
async def handle_vac_admin_mod_callback(callback: CallbackQuery, callback_data: VacAdminModCB) -> None:
    if not _is_admin(callback.from_user):
        await callback.answer("⛔ Недостаточно прав", show_alert=True)
        return

    storage = get_vacancy_storage()
    if storage is None:
        await callback.answer("⛔ Модуль вакансий выключен", show_alert=True)
        return

    base_text = ""
    if callback.message:
        base_text = (
            callback.message.html_text
            if hasattr(callback.message, "html_text")
            else (callback.message.text or "")
        )

    if callback_data.action == "ban_emp":
        vacancy = await storage.get_vacancy_by_id(callback_data.vacancy_id)
        if vacancy is None:
            await callback.answer("Вакансия не найдена", show_alert=True)
            return

        added_by = callback.from_user.id if callback.from_user else None
        if vacancy.employer_id:
            await storage.add_blocklist_rule(
                rule_type="employer_id",
                pattern=vacancy.employer_id,
                reason="user_report",
                added_by=added_by,
            )
        elif vacancy.employer_name:
            await storage.add_blocklist_rule(
                rule_type="employer_regex",
                pattern=re.escape(vacancy.employer_name),
                reason="user_report",
                added_by=added_by,
            )

        if callback.message:
            await callback.message.edit_text(
                f"{base_text}\n\n🚫 Работодатель добавлен в глобальный блок-лист",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
                disable_web_page_preview=True,
            )
        await callback.answer("Работодатель забанен")
        return

    if callback_data.action == "false_pos":
        if callback.message:
            await callback.message.edit_text(
                f"{base_text}\n\n✅ Помечено как ложная тревога",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
                disable_web_page_preview=True,
            )
        await callback.answer("Помечено как ложная тревога")
        return

    await callback.answer("Неизвестное действие", show_alert=True)


async def _build_vac_status_text(storage: Any) -> str:
    from src.fl_ai import FL_AI_STATS

    counts = await storage.count_users_by_status()
    rules = await storage.list_blocklist_rules()
    preapproved = await storage.list_preapproved_usernames()
    pro_users_count = 0
    if hasattr(storage, "count_active_pro_users"):
        try:
            pro_users_count = int(await storage.count_active_pro_users())
        except Exception:
            pro_users_count = 0
    teaser_counts: Dict[str, int] = {"pending": 0, "sent": 0, "failed": 0}
    if hasattr(storage, "count_pending_teasers_by_status"):
        try:
            teaser_counts = await storage.count_pending_teasers_by_status()
        except Exception:
            pass

    last_ingest = VACANCY_STATS.get("last_ingest_at")
    last_ingest_str = last_ingest.strftime("%H:%M:%S UTC") if last_ingest else "—"
    last_dispatch = VACANCY_STATS.get("last_dispatch_at")
    last_dispatch_str = last_dispatch.strftime("%H:%M:%S UTC") if last_dispatch else "—"
    last_errors = VACANCY_STATS.get("last_errors") or []

    hh_status = VACANCY_STATS.get("hh_status")
    llm_today = LLM_DAILY_QUOTA.current_count()
    fl_llm_today = FL_LLM_DAILY_QUOTA.current_count()
    llm_limit = int(settings.LLM_MAX_CALLS_PER_DAY)

    lines = [
        "📊 <b>Телеметрия модуля вакансий</b>",
        f"• Циклов сбора: <b>{VACANCY_STATS.get('cycles_total', 0)}</b> (последний: {last_ingest_str})",
        f"• Последняя рассылка: {last_dispatch_str}",
        f"• Сырые: HH <b>{VACANCY_STATS.get('hh_raw', 0)}</b> | TG <b>{VACANCY_STATS.get('tg_raw', 0)}</b> | "
        f"Habr <b>{VACANCY_STATS.get('habr_raw', 0)}</b> | Kadrof <b>{VACANCY_STATS.get('kadrof_raw', 0)}</b> | "
        f"Budu <b>{VACANCY_STATS.get('budu_raw', 0)}</b>",
        f"• Сохранено новых: <b>{VACANCY_STATS.get('saved_new', 0)}</b> "
        f"(✓ {VACANCY_STATS.get('clean', 0)} / ⚠ {VACANCY_STATS.get('suspect', 0)} / ✕ {VACANCY_STATS.get('rejected', 0)})",
        f"• LLM проверок: <b>{VACANCY_STATS.get('llm_checked', 0)}</b>",
        f"• Groq сегодня: 120b (вакансии): <b>{llm_today}/{llm_limit}</b> | 20b (фриланс): <b>{fl_llm_today}/{llm_limit}</b>",
        f"• Очередь тизеров (fl_pending_teasers): pending <b>{teaser_counts.get('pending', 0)}</b> / "
        f"sent <b>{teaser_counts.get('sent', 0)}</b> / failed <b>{teaser_counts.get('failed', 0)}</b>",
        f"• Фриланс ИИ: проверено <b>{FL_AI_STATS.get('checked', 0)}</b> | отсеяно мусора <b>{FL_AI_STATS.get('junk_filtered', 0)}</b> | с ИИ <b>{FL_AI_STATS.get('ai_solvable', 0)}</b>",
        f"• В очереди / Отправлено DM: <b>{VACANCY_STATS.get('enqueued', 0)}</b> / <b>{VACANCY_STATS.get('dm_sent_total', 0)}</b>",
        f"• Ошибки DM / Блокировки / Тишина: <b>{VACANCY_STATS.get('dm_failed_total', 0)}</b> / "
        f"<b>{VACANCY_STATS.get('dm_blocked_total', 0)}</b> / <b>{VACANCY_STATS.get('dm_quiet_deferred', 0)}</b>",
        f"• Пользователи: approved <b>{counts.get('approved', 0)}</b> | pending <b>{counts.get('pending', 0)}</b> | banned <b>{counts.get('banned', 0)}</b> (whitelist: <b>{len(preapproved)}</b>)",
        f"• Подписки Pro (активных): <b>{pro_users_count}</b>",
        f"• Правил в блок-листе: <b>{len(rules)}</b>",
    ]
    if hh_status == "skipped (no token)":
        lines.insert(4, "• HH: <code>hh: skipped (no token)</code>")
    if last_errors:
        err_str = "; ".join(html.escape(str(e)) for e in last_errors[-3:])
        lines.append(f"• Последние ошибки: <code>{err_str}</code>")
    return "\n".join(lines)


async def _execute_vac_run_now(storage: Any, bot: Any) -> str:
    tg_channels = parse_tg_channels_csv(settings.VACANCY_TG_CHANNELS)
    ingest_res = await run_vacancy_ingest_cycle(
        storage=storage,
        bot=bot,
        hh_user_agent=settings.HH_USER_AGENT,
        hh_access_token=settings.HH_ACCESS_TOKEN,
        tg_channels=tg_channels,
        llm_api_key=settings.LLM_API_KEY,
        llm_base_url=settings.LLM_BASE_URL,
        llm_model=settings.LLM_MODEL,
    )

    dispatch_res = {"sent": 0, "failed": 0, "blocked": 0, "quiet_deferred": 0}
    if bot is not None:
        dispatch_res = await dispatch_pending_deliveries(bot, storage, limit=40)

    return (
        f"{ico('fire')} <b>Ручной прогон завершён</b>\n"
        f"• new: <b>{ingest_res['saved_new']}</b> | clean: <b>{ingest_res['clean']}</b> | "
        f"enqueued: <b>{ingest_res['enqueued']}</b>\n"
        f"• sent: <b>{dispatch_res['sent']}</b> | quiet_deferred: <b>{dispatch_res['quiet_deferred']}</b> | "
        f"failed: <b>{dispatch_res['failed']}</b>"
    )


@vacancies_router.message(Command("vac_status"))
async def handle_vac_status(message: Message) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    text = await _build_vac_status_text(storage)
    await safe_answer(message, text, parse_mode=ParseMode.HTML)


@vacancies_router.message(Command("vac_run_now"))
async def handle_vac_run_now(message: Message) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    text = await _execute_vac_run_now(storage, message.bot)
    await safe_answer(message, text, parse_mode=ParseMode.HTML)


@vacancies_router.message(Command("vac_purge_old"))
async def handle_vac_purge_old(message: Message) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    deleted = await storage.purge_vacancies()
    await safe_answer(
        message,
        f"{ico('trash')} Очищено старых вакансий: <b>{deleted}</b> (пользователи, фильтры и блок-лист сохранены).",
        parse_mode=ParseMode.HTML,
    )


# ---------------- Interactive /admin panel (v2.3) ----------------

def _build_admin_back_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            "Назад в /admin",
            "back",
            callback_data=VacAdminPanelCB(action="main").pack(),
        )
    )
    return builder.as_markup()


def _build_admin_main_screen() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"{ico('settings')} <b>Админ-панель модуля вакансий</b>\n\n"
        "<blockquote>"
        "• <b>Статус</b> — БД, воркеры и расход Groq LLM\n"
        "• <b>Аналитика (7д)</b> — конверсия источников вакансий и фриланса\n"
        "• <b>Запустить сбор</b> — принудительный цикл прямо сейчас\n"
        "• <b>Доступы</b> — выдать доступ по @username или отозвать\n"
        "• <b>Блок-лист</b> — забанить компанию или стоп-слово\n"
        "• <b>Кэш</b> — очистить старые вакансии (фильтры сохранятся)"
        "</blockquote>"
    )
    builder = InlineKeyboardBuilder()
    builder.row(
        btn("Статус", "stats", callback_data=VacAdminPanelCB(action="status").pack()),
        btn("Аналитика (7д)", "stats", callback_data=VacAdminPanelCB(action="analytics_7d").pack()),
    )
    builder.row(
        btn("Запустить сбор", "play", callback_data=VacAdminPanelCB(action="run_now").pack()),
        btn("Очистить кэш", "trash", callback_data=VacAdminPanelCB(action="purge").pack()),
    )
    builder.row(
        btn("Предпросмотр TG", "search", callback_data=VacAdminPanelCB(action="peek", value="tg").pack()),
        btn("Предпросмотр Habr", "search", callback_data=VacAdminPanelCB(action="peek", value="habr").pack()),
    )
    builder.row(
        btn("Доступы / @user", "users", callback_data=VacAdminPanelCB(action="access").pack()),
        btn("Блок-лист", "ban", callback_data=VacAdminPanelCB(action="blocklist").pack()),
    )
    return text, builder.as_markup()


async def _build_admin_analytics_7d_screen(storage: Any) -> tuple[str, InlineKeyboardMarkup]:
    data = await storage.get_source_analytics_7d(days=7)
    vac_map = data.get("vacancies") or {}
    fl = data.get("freelance") or {}
    fl_seen = fl.get("seen_by_source") or {}
    fl_content_dups = int(fl.get("content_hashes_7d") or 0)
    teasers = fl.get("teasers") or {}

    lines = [
        "▪ <b>Аналитика конверсии (7 дней)</b>\n",
        "<b>Вакансии (всего / ✓ clean / ✕ rej / LLM / DM):</b>",
    ]
    for src in ("habr", "tg", "kadrof", "budu", "hh"):
        st = vac_map.get(src) or {}
        lines.append(
            f"• <code>{src:<6}</code>: <b>{st.get('total', 0)}</b> / "
            f"✓ {st.get('clean', 0)} / ✕ {st.get('rejected', 0)} / "
            f"LLM {st.get('llm_checked', 0)} / DM <b>{st.get('delivered', 0)}</b>"
        )

    lines.append("\n<b>Фриланс (fl_seen_hashes за 7д):</b>")
    lines.append(
        f"• kwork: <b>{fl_seen.get('kwork', 0)}</b> | "
        f"reddit: <b>{fl_seen.get('reddit', 0)}</b> | "
        f"tg_freelance: <b>{fl_seen.get('tg_freelance', 0)}</b> | "
        f"unknown: <b>{fl_seen.get('unknown', 0)}</b>"
    )
    lines.append(f"• Контентных хешей (fl_seen_content_hashes): <b>{fl_content_dups}</b>")
    lines.append(
        f"• Тизеры (fl_pending_teasers): pending <b>{teasers.get('pending', 0)}</b> / "
        f"sent <b>{teasers.get('sent', 0)}</b> / failed <b>{teasers.get('failed', 0)}</b>"
    )

    builder = InlineKeyboardBuilder()
    builder.row(
        btn("Обновить", "refresh", callback_data=VacAdminPanelCB(action="analytics_7d").pack()),
        btn("Назад в /admin", "back", callback_data=VacAdminPanelCB(action="main").pack()),
    )
    return "\n".join(lines), builder.as_markup()


async def _build_admin_access_screen(storage: Any) -> tuple[str, InlineKeyboardMarkup]:
    users = await storage.list_users(limit=20)
    approved_users = [u for u in users if u.access_status == "approved"]
    preapproved = await storage.list_preapproved_usernames()

    lines = [f"{ico('users')} <b>Управление доступами</b>\n"]
    if approved_users:
        lines.append("<b>Активные (approved):</b>")
        for u in approved_users[:15]:
            uname = f"@{html.escape(u.username)}" if u.username else "без username"
            role_tag = " [admin]" if u.role == "admin" else ""
            lines.append(f"• <code>{u.telegram_id}</code> {uname}{role_tag}")
    else:
        lines.append("<b>Активные (approved):</b> <i>нет</i>")

    lines.append("")
    if preapproved:
        lines.append("<b>Ожидают входа (whitelist @username):</b>")
        for uname in preapproved[:15]:
            lines.append(f"• @{html.escape(uname)}")
    else:
        lines.append("<b>Ожидают входа (whitelist @username):</b> <i>пусто</i>")

    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            "+ Добавить @username",
            "plus",
            callback_data=VacAdminPanelCB(action="ask_whitelist").pack(),
        )
    )
    for u in approved_users:
        if u.role == "admin" or (settings.ADMIN_USER_ID and u.telegram_id == settings.ADMIN_USER_ID):
            continue
        label = f"Отозвать @{u.username}" if u.username else f"Отозвать {u.telegram_id}"
        builder.row(
            btn(
                label[:40],
                "cross",
                callback_data=VacAdminPanelCB(action="revoke_uid", value=str(u.telegram_id)).pack(),
            )
        )
    for uname in preapproved[:5]:
        builder.row(
            btn(
                f"Убрать @{uname}"[:40],
                "cross",
                callback_data=VacAdminPanelCB(action="del_pre", value=uname[:40]).pack(),
            )
        )
    builder.row(
        btn(
            "Назад в /admin",
            "back",
            callback_data=VacAdminPanelCB(action="main").pack(),
        )
    )
    return "\n".join(lines), builder.as_markup()


async def _build_admin_blocklist_screen(storage: Any) -> tuple[str, InlineKeyboardMarkup]:
    rules = await storage.list_blocklist_rules()
    lines = [f"{ico('ban')} <b>Глобальный блок-лист ({len(rules)})</b>\n"]
    if rules:
        for idx, r in enumerate(rules[:20], start=1):
            reason_part = f" — {html.escape(r.reason)}" if r.reason else ""
            lines.append(
                f"{idx}. <b>{html.escape(r.rule_type)}</b>: <code>{html.escape(r.pattern)}</code>{reason_part}"
            )
        if len(rules) > 20:
            lines.append(f"\n<i>… и ещё {len(rules) - 20} правил</i>")
    else:
        lines.append("<i>Блок-лист пока пуст.</i>")

    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            "+ Забанить компанию",
            "ban",
            callback_data=VacAdminPanelCB(action="ask_ban_company").pack(),
        ),
        btn(
            "+ Забанить слово",
            "ban",
            callback_data=VacAdminPanelCB(action="ask_ban_word").pack(),
        ),
    )
    builder.row(
        btn(
            "Назад в /admin",
            "back",
            callback_data=VacAdminPanelCB(action="main").pack(),
        )
    )
    return "\n".join(lines), builder.as_markup()


@vacancies_router.message(Command("admin"))
async def handle_admin_panel(message: Message) -> None:
    if not _is_admin(message.from_user):
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    if message.from_user:
        _ADMIN_PENDING_INPUT.pop(message.from_user.id, None)

    text, kb = _build_admin_main_screen()
    await safe_answer(message, text, parse_mode=ParseMode.HTML, reply_markup=kb)


@vacancies_router.callback_query(VacAdminPanelCB.filter())
async def handle_admin_panel_callback(
    callback: CallbackQuery,
    callback_data: VacAdminPanelCB,
) -> None:
    if not _is_admin(callback.from_user):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    storage = get_vacancy_storage()
    if storage is None:
        await callback.answer("⛔ Модуль вакансий выключен", show_alert=True)
        return

    admin_id = callback.from_user.id
    action = callback_data.action
    val = callback_data.value

    if action == "main":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text, kb = _build_admin_main_screen()
        if callback.message:
            await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        await callback.answer()
        return

    if action == "status":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text = await _build_vac_status_text(storage)
        if callback.message:
            await safe_edit_text(
                callback.message,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
            )
        await callback.answer()
        return

    if action == "analytics_7d":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text, kb = await _build_admin_analytics_7d_screen(storage)
        if callback.message:
            await safe_edit_text(
                callback.message,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        await callback.answer()
        return

    if action == "run_now":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text = await _execute_vac_run_now(storage, callback.bot)
        if callback.message:
            await safe_edit_text(
                callback.message,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
            )
        await callback.answer("Цикл завершён")
        return

    if action == "peek" and val in ("tg", "habr", "hh", "all"):
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text = await _build_peek_vacancies_text(val)
        if callback.message:
            await safe_edit_text(
                callback.message,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
                disable_web_page_preview=True,
            )
        await callback.answer()
        return

    if action == "purge":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        deleted = await storage.purge_vacancies()
        text = (
            f"{ico('trash')} Очищено старых вакансий: <b>{deleted}</b> "
            "(пользователи, фильтры и блок-лист сохранены)."
        )
        if callback.message:
            await safe_edit_text(
                callback.message,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
            )
        await callback.answer("Кэш очищен")
        return

    if action == "access":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text, kb = await _build_admin_access_screen(storage)
        if callback.message:
            await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        await callback.answer()
        return

    if action == "revoke_uid" and val.isdigit():
        target_id = int(val)
        if settings.ADMIN_USER_ID and target_id == settings.ADMIN_USER_ID:
            await callback.answer("Нельзя отозвать доступ администратора", show_alert=True)
            return
        await storage.set_user_access(target_id, "banned")
        text, kb = await _build_admin_access_screen(storage)
        if callback.message:
            await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        await callback.answer("Доступ отозван")
        return

    if action == "del_pre" and val:
        await storage.remove_preapproved_username(val)
        text, kb = await _build_admin_access_screen(storage)
        if callback.message:
            await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        await callback.answer("Удалено из whitelist")
        return

    if action == "blocklist":
        _ADMIN_PENDING_INPUT.pop(admin_id, None)
        text, kb = await _build_admin_blocklist_screen(storage)
        if callback.message:
            await safe_edit_text(callback.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        await callback.answer()
        return

    if action in ("ask_whitelist", "ask_ban_company", "ask_ban_word"):
        mode_map = {
            "ask_whitelist": (
                "add_whitelist",
                f"{ico('users')} <b>Добавить в whitelist</b>\n\nОтправьте следующим сообщением <code>@username</code> пользователя.",
                "access",
            ),
            "ask_ban_company": (
                "ban_company",
                f"{ico('ban')} <b>Забанить компанию</b>\n\nОтправьте следующим сообщением название компании.",
                "blocklist",
            ),
            "ask_ban_word": (
                "ban_word",
                f"{ico('ban')} <b>Забанить стоп-слово</b>\n\nОтправьте следующим сообщением слово или фразу для глобального блок-листа.",
                "blocklist",
            ),
        }
        mode, prompt_text, back_action = mode_map[action]
        _ADMIN_PENDING_INPUT[admin_id] = {"mode": mode, "panel_message": callback.message}
        cancel_kb = InlineKeyboardBuilder()
        cancel_kb.row(
            btn("Отмена", "back", callback_data=VacAdminPanelCB(action=back_action).pack())
        )
        if callback.message:
            await safe_edit_text(
                callback.message,
                prompt_text,
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb.as_markup(),
            )
        await callback.answer()
        return

    await callback.answer("Неизвестное действие", show_alert=True)


@vacancies_router.message(
    F.from_user.func(lambda u: bool(u and _is_admin(u) and u.id in _ADMIN_PENDING_INPUT))
    & F.text
    & ~F.text.startswith("/")
)
async def handle_admin_pending_input(message: Message) -> None:
    if not _is_admin(message.from_user):
        return
    admin_id = message.from_user.id
    state = _ADMIN_PENDING_INPUT.pop(admin_id, None)
    if not state:
        return

    storage = get_vacancy_storage()
    if storage is None:
        await message.answer("⛔ Хранилище модуля вакансий не инициализировано.")
        return

    raw_text = (message.text or "").strip()
    mode = state.get("mode")

    if mode == "add_whitelist":
        norm = normalize_username(raw_text.split()[0] if raw_text else "")
        if not norm:
            await safe_answer(
                message,
                f"{ico('cross')} Некорректный username. Попробуйте снова через /admin.",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
            )
            return
        existing = await storage.get_user_by_username(norm)
        if existing is not None:
            await storage.set_user_access(existing.telegram_id, "approved")
            await storage.ensure_default_filter(existing.telegram_id)
            notice = f"{ico('check')} Пользователь @{html.escape(norm)} сразу одобрен.\n\n"
        else:
            await storage.add_preapproved_username(norm, added_by=admin_id)
            notice = f"{ico('check')} @{html.escape(norm)} добавлен в whitelist (авто-одобрение при входе).\n\n"
        screen_text, kb = await _build_admin_access_screen(storage)
        await safe_answer(message, notice + screen_text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if mode == "ban_company":
        if not raw_text:
            await safe_answer(
                message,
                f"{ico('cross')} Пустое название компании.",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
            )
            return
        await storage.add_blocklist_rule(
            rule_type="employer_regex",
            pattern=re.escape(raw_text),
            reason="admin_panel",
            added_by=admin_id,
        )
        screen_text, kb = await _build_admin_blocklist_screen(storage)
        notice = f"{ico('ban')} Компания <code>{html.escape(raw_text)}</code> добавлена в блок-лист.\n\n"
        await safe_answer(message, notice + screen_text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if mode == "ban_word":
        if not raw_text:
            await safe_answer(
                message,
                f"{ico('cross')} Пустое стоп-слово.",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_admin_back_keyboard(),
            )
            return
        await storage.add_blocklist_rule(
            rule_type="text_regex",
            pattern=re.escape(raw_text),
            reason="admin_panel",
            added_by=admin_id,
        )
        screen_text, kb = await _build_admin_blocklist_screen(storage)
        notice = f"{ico('ban')} Стоп-слово <code>{html.escape(raw_text)}</code> добавлено в блок-лист.\n\n"
        await safe_answer(message, notice + screen_text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
