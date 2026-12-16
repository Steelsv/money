from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import time
from typing import Dict, List, Optional, Set

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.config import settings
from src.ui_icons import btn, ico, safe_send_message, strip_custom_emoji_html
from src.vacancies.antifraud import has_explicit_no_calls_or_sales
from src.vacancies.models import NormalizedVacancy, strip_leading_emojis
from src.vacancies.quality import build_clean_summary, clean_full_description
from src.vacancies.storage import VacancyStorage, normalize_username

logger = logging.getLogger(__name__)

CATEGORY_LABELS_RU: Dict[str, str] = {
    "support_chat": "Чат-поддержка",
    "moderator": "Модерация",
    "assistant": "Ассистент",
    "it": "IT / QA",
    "design_marketing": "Дизайн / Маркетинг",
    "sales": "Продажи",
    "other": "Другое",
}

CATEGORY_EMOJIS: Dict[str, str] = {
    "support_chat": "💬",
    "moderator": "🛡",
    "assistant": "📋",
    "it": "💻",
    "design_marketing": "🎨",
    "sales": "📈",
    "other": "💼",
}

_SOURCE_NAMES: Dict[str, str] = {
    "hh": "HeadHunter",
    "habr": "Habr Career",
    "tg": "Telegram",
    "kadrof": "Kadrof.ru",
    "budu": "Budu.jobs",
}


class VacReportCB(CallbackData, prefix="vac_rep"):
    delivery_id: int
    vacancy_id: int


class VacCardCB(CallbackData, prefix="vac_crd"):
    action: str  # "expand" | "collapse" | "mute_emp"
    vacancy_id: int
    delivery_id: int = 0


def can_mute_employer(vacancy: NormalizedVacancy) -> bool:
    """Return True if vacancy has a concrete employer name (not a @channel handle) that can be muted."""
    raw = (vacancy.employer_name or "").strip()
    if not raw or raw.startswith("@"):
        return False
    if raw.lower() in ("не указан", "работодатель не указан"):
        return False
    return True


def is_in_quiet_hours(
    now_utc: datetime,
    tz_offset_hours: int,
    quiet_start_hour: Optional[int],
    quiet_end_hour: Optional[int],
) -> bool:
    """Return True if user's local hour currently falls into their quiet hours window."""
    if quiet_start_hour is None or quiet_end_hour is None:
        return False
    if quiet_start_hour == quiet_end_hour:
        return False
    local_hour = (now_utc.hour + tz_offset_hours) % 24
    if quiet_start_hour < quiet_end_hour:
        return quiet_start_hour <= local_hour < quiet_end_hour
    # Overnight window (e.g. 23..8)
    return local_hour >= quiet_start_hour or local_hour < quiet_end_hour


_CURRENCY_SYMBOLS: Dict[str, str] = {
    "RUR": "₽",
    "RUB": "₽",
    "USD": "$",
    "EUR": "€",
}


def _format_dm_salary(v: NormalizedVacancy) -> str:
    if v.salary_from is None and v.salary_to is None:
        return "не указана"
    cur_code = (v.currency or "RUR").upper()
    cur = _CURRENCY_SYMBOLS.get(cur_code, html.escape(v.currency or "₽"))
    if v.salary_from is not None and v.salary_to is not None:
        if v.salary_from == v.salary_to:
            return f"{v.salary_from:,} {cur}".replace(",", " ")
        return f"{v.salary_from:,}–{v.salary_to:,} {cur}".replace(",", " ")
    if v.salary_from is not None:
        return f"от {v.salary_from:,} {cur}".replace(",", " ")
    return f"до {v.salary_to:,} {cur}".replace(",", " ")


def build_vacancy_dm_text(vacancy: NormalizedVacancy, expanded: bool = False) -> str:
    """Format an ultra-compact 4-5 line alert or expanded HTML card with <blockquote expandable>."""
    cats = vacancy.categories or ["other"]

    cleaned_title = strip_leading_emojis(vacancy.title or "") or "Удалённая вакансия"
    safe_title = html.escape(cleaned_title)
    salary_str = _format_dm_salary(vacancy)

    raw_employer = (vacancy.employer_name or "").strip()
    employer_or_source = (
        html.escape(raw_employer)
        if raw_employer
        else html.escape(_SOURCE_NAMES.get(vacancy.source, "Работодатель не указан"))
    )

    wf_set = {w.upper() for w in (vacancy.work_format_ids or []) if w}
    if "REMOTE" in wf_set:
        remote_label = "Удалённо"
    else:
        remote_label = html.escape(vacancy.city_or_region or "РФ / Удалённо")

    if vacancy.no_experience_ok and not vacancy.requires_portfolio:
        experience_short = "Без опыта"
        experience_label = "Без опыта и портфолио"
    elif vacancy.no_experience_ok:
        experience_short = "Без опыта (портфолио)"
        experience_label = "Без опыта (портфолио)"
    elif vacancy.experience_level == "junior":
        experience_short = "Junior"
        experience_label = "Junior"
    elif vacancy.experience_level == "middle_plus":
        experience_short = "С опытом"
        experience_label = "С опытом"
    else:
        experience_short = "Опыт не указан"
        experience_label = "Опыт не указан"

    if not expanded:
        exp_prefix = f"{ico('grad')} " if vacancy.no_experience_ok else ""
        lines = [
            f"{ico('bell')} <b>Новая вакансия</b>",
            f"<b>{safe_title}</b>",
            f"{ico('money')} ЗП: <b>{salary_str}</b> · {ico('company')} {employer_or_source}",
            f"{ico('globe')} {remote_label} · {exp_prefix}{experience_short}",
        ]
        if vacancy.quality_score >= 65:
            lines.append(f"{ico('fire')} Топ-предложение ({int(vacancy.quality_score)}/100)")
        return "\n".join(lines)

    # Expanded mode
    categories_ru = ", ".join(html.escape(CATEGORY_LABELS_RU.get(c, c)) for c in cats)
    full_clean = clean_full_description(vacancy.description_clean or "", max_len=1800)
    if not full_clean:
        full_clean = (vacancy.summary_clean or "").strip() or build_clean_summary(
            cleaned_title,
            vacancy.description_clean or "",
            vacancy.employer_name,
        ) or "Подробное описание доступно по ссылке."
    safe_full = html.escape(full_clean)

    verdict_ru = {
        "clean": "чисто",
        "suspect": "требует внимания",
        "rejected": "отклонено",
    }.get(vacancy.bait_verdict, vacancy.bait_verdict or "чисто")
    trust_parts = [f"{verdict_ru} (риск {int(vacancy.bait_score)}/100)"]
    if vacancy.has_calls:
        trust_parts.append("возможны звонки")
    elif has_explicit_no_calls_or_sales(vacancy.description_clean):
        trust_parts.append("без звонков")
    if vacancy.llm_checked:
        trust_parts.append("LLM")
    if vacancy.quality_score > 0:
        trust_parts.append(f"качество {int(vacancy.quality_score)}/100")
    trust_and_quality_summary = html.escape(" · ".join(trust_parts))

    source_name = html.escape(_SOURCE_NAMES.get(vacancy.source, vacancy.source or "Источник"))
    footer_note = f"Источник: {source_name} · Направления: {categories_ru}"

    return (
        f"<b>{safe_title}</b>\n\n"
        f"<b>Описание</b>\n"
        f"<blockquote expandable>{safe_full}</blockquote>\n\n"
        f"<b>Условия и проверка:</b>\n"
        f"<blockquote>{ico('money')} ЗП: {salary_str}\n"
        f"{ico('company')} Компания: {employer_or_source}\n"
        f"{ico('globe')} Формат: {remote_label} · {experience_label}\n"
        f"{ico('shield')} Фильтры: {trust_and_quality_summary}</blockquote>\n\n"
        f"<i>{footer_note}</i>"
    )


def build_vacancy_dm_keyboard(
    delivery_id: int,
    vacancy_id: int,
    url: str,
    expanded: bool = False,
    can_mute_employer: bool = True,
) -> InlineKeyboardMarkup:
    """Build v2.3 inline keyboard with monochrome custom emoji icons."""
    builder = InlineKeyboardBuilder()
    if not expanded:
        builder.row(
            btn(
                "Открыть вакансию",
                "briefcase",
                callback_data=VacCardCB(
                    action="expand",
                    vacancy_id=vacancy_id,
                    delivery_id=delivery_id,
                ).pack(),
            )
        )
        return builder.as_markup()

    if url:
        builder.row(btn("Откликнуться", "link", url=url))

    builder.row(
        btn(
            "Свернуть",
            "back",
            callback_data=VacCardCB(
                action="collapse",
                vacancy_id=vacancy_id,
                delivery_id=delivery_id,
            ).pack(),
        ),
        btn(
            "Пожаловаться",
            "flag",
            callback_data=VacReportCB(delivery_id=delivery_id, vacancy_id=vacancy_id).pack(),
        ),
    )

    if can_mute_employer:
        builder.row(
            btn(
                "Скрыть компанию",
                "mute",
                callback_data=VacCardCB(
                    action="mute_emp",
                    vacancy_id=vacancy_id,
                    delivery_id=delivery_id,
                ).pack(),
            )
        )
    return builder.as_markup()


def build_vacancy_channel_text(
    vacancy: NormalizedVacancy,
    bot_username: Optional[str] = None,
) -> str:
    """Format showcase channel card in strict Unicode style (never <tg-emoji>) with bot link."""
    base_text = strip_custom_emoji_html(build_vacancy_dm_text(vacancy, expanded=False))
    bot_uname = (bot_username if bot_username is not None else getattr(settings, "BOT_USERNAME", "") or "").strip().lstrip("@")
    if bot_uname:
        safe_bot = html.escape(bot_uname)
        return (
            f"{base_text}\n\n"
            f"{ico('settings', use_custom=False)} Персональные фильтры в DM: "
            f"<a href=\"https://t.me/{safe_bot}?start=jobs\">@{safe_bot}</a>"
        )
    return base_text


def build_vacancy_channel_keyboard(url: str) -> Optional[InlineKeyboardMarkup]:
    """Build showcase channel keyboard with a single URL apply button in strict Unicode style."""
    if not url:
        return None
    builder = InlineKeyboardBuilder()
    builder.row(btn("Откликнуться", "link", use_custom=False, url=url))
    return builder.as_markup()


def build_limit_upsell_text(free_daily_limit: int, pro_price_xtr: int, pro_days: int) -> str:
    """Compact Unicode-only notice sent at most once per UTC day when free DM quota is reached."""
    return (
        f"{ico('star', use_custom=False)} <b>Дневной лимит ({int(free_daily_limit)}) исчерпан</b>\n\n"
        f"Появились ещё подходящие удалённые вакансии, но на тарифе Free доставка ограничена "
        f"до {int(free_daily_limit)} в сутки.\n"
        f"Оформите <b>Pro</b> на {int(pro_days)} дн. за <b>{int(pro_price_xtr)} Stars</b> — безлимит и мгновенная доставка."
    )


def build_limit_upsell_keyboard(pro_price_xtr: int) -> InlineKeyboardMarkup:
    """Inline button routing straight to the Stars checkout callback."""
    from src.vacancies.router import VacSettingsCB

    builder = InlineKeyboardBuilder()
    builder.row(
        btn(
            f"Оформить Pro · {int(pro_price_xtr)} Stars",
            "star",
            use_custom=False,
            callback_data=VacSettingsCB(action="buy_pro").pack(),
        )
    )
    return builder.as_markup()


def build_daily_digest_text(vacancies: List[NormalizedVacancy]) -> str:
    """Format daily top-5 verified clean vacancies digest in strict Unicode style (no <tg-emoji>)."""
    lines: List[str] = [
        f"{ico('fire', use_custom=False)} <b>Топ вакансий за 24 часа</b>",
        "",
    ]
    for idx, vac in enumerate(vacancies[:5], start=1):
        cleaned_title = strip_leading_emojis(vac.title or "") or "Удалённая вакансия"
        if len(cleaned_title) > 72:
            cleaned_title = cleaned_title[:69].rstrip() + "..."
        safe_title = html.escape(cleaned_title)
        sal = _format_dm_salary(vac)
        score = int(vac.quality_score or 0)
        url = html.escape(vac.url or "", quote=True)
        if url:
            lines.append(
                f"{idx}. <a href=\"{url}\">{safe_title}</a> · {sal} · {score}/100"
            )
        else:
            lines.append(f"{idx}. <b>{safe_title}</b> · {sal} · {score}/100")
    lines.append("")
    lines.append(f"{ico('settings', use_custom=False)} Настройка дайджеста и фильтров: /jobs")
    return strip_custom_emoji_html("\n".join(lines))


def _is_unlimited_vacancy_user(
    *,
    user_id: int,
    role: str,
    plan: str,
    plan_expires_at: Optional[datetime],
    username: Optional[str],
    preapproved_usernames: set[str],
    admin_user_id: Optional[int],
    now_utc: datetime,
) -> bool:
    if admin_user_id is not None and int(user_id) == int(admin_user_id):
        return True
    if (role or "").lower() == "admin":
        return True
    norm_plan = (plan or "free").lower()
    if norm_plan == "whitelist":
        return True
    if norm_plan == "pro":
        if plan_expires_at is None:
            return True
        exp = (
            plan_expires_at.replace(tzinfo=timezone.utc)
            if plan_expires_at.tzinfo is None
            else plan_expires_at.astimezone(timezone.utc)
        )
        if exp > now_utc:
            return True
    norm_uname = normalize_username(username)
    if norm_uname and norm_uname in preapproved_usernames:
        return True
    return False


async def dispatch_pending_deliveries(
    bot: Bot,
    storage: VacancyStorage,
    *,
    limit: int = 50,
    now_utc: Optional[datetime] = None,
    global_delay_sec: float = 0.05,
    per_user_delay_sec: float = 1.0,
    free_daily_limit: Optional[int] = None,
) -> Dict[str, int]:
    """Send pending DM deliveries respecting quiet hours, free-plan daily limits, and Telegram rate limits."""
    stats: Dict[str, int] = {
        "sent": 0,
        "failed": 0,
        "blocked": 0,
        "quiet_deferred": 0,
        "limit_deferred": 0,
    }
    pending = await storage.fetch_pending_deliveries(limit=limit)
    if not pending:
        return stats

    current_utc = now_utc or datetime.now(timezone.utc)
    effective_free_limit = (
        max(0, int(free_daily_limit))
        if free_daily_limit is not None
        else max(0, int(getattr(settings, "VACANCY_FREE_DAILY_LIMIT", 0)))
    )
    preapproved_usernames: set[str] = set()
    if effective_free_limit > 0 and hasattr(storage, "list_preapproved_usernames"):
        try:
            preapproved_usernames = set(await storage.list_preapproved_usernames())
        except Exception:
            preapproved_usernames = set()
    sent_today_cache: Dict[int, int] = {}
    today_utc = current_utc.date()
    limit_notified_users: Set[int] = set()

    last_global_sent: Optional[float] = None
    last_user_sent: Dict[int, float] = {}

    for item in pending:
        if is_in_quiet_hours(
            current_utc,
            item.tz_offset_hours,
            item.quiet_start_hour,
            item.quiet_end_hour,
        ):
            stats["quiet_deferred"] += 1
            continue

        if effective_free_limit > 0:
            is_unlimited = _is_unlimited_vacancy_user(
                user_id=item.user_id,
                role=item.user_role,
                plan=item.user_plan,
                plan_expires_at=item.user_plan_expires_at,
                username=item.user_username,
                preapproved_usernames=preapproved_usernames,
                admin_user_id=getattr(settings, "ADMIN_USER_ID", None),
                now_utc=current_utc,
            )
            if not is_unlimited:
                if item.user_id not in sent_today_cache:
                    sent_today_cache[item.user_id] = await storage.count_user_sent_deliveries_today(
                        item.user_id, now_utc=current_utc
                    )
                if sent_today_cache[item.user_id] >= effective_free_limit:
                    if hasattr(storage, "mark_delivery_skipped_limit"):
                        await storage.mark_delivery_skipped_limit(item.delivery_id)
                    stats["limit_deferred"] += 1
                    already_notified = (
                        item.user_id in limit_notified_users
                        or item.user_last_limit_notice_day == today_utc
                    )
                    if not already_notified:
                        limit_notified_users.add(item.user_id)
                        pro_price = int(getattr(settings, "VACANCY_PRO_PRICE_XTR", 100))
                        pro_days = int(getattr(settings, "VACANCY_PRO_DAYS", 30))
                        upsell_text = build_limit_upsell_text(
                            effective_free_limit, pro_price, pro_days
                        )
                        upsell_kb = build_limit_upsell_keyboard(pro_price)
                        try:
                            await safe_send_message(
                                bot,
                                chat_id=item.user_id,
                                text=upsell_text,
                                reply_markup=upsell_kb,
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                            if hasattr(storage, "mark_user_limit_notice_day"):
                                await storage.mark_user_limit_notice_day(item.user_id, today_utc)
                        except TelegramForbiddenError:
                            await storage.update_user_settings(item.user_id, is_active=False)
                        except Exception as upsell_exc:
                            logger.warning(
                                f"[vacancies] Failed to send limit upsell to {item.user_id}: {upsell_exc}"
                            )
                    continue

        # Enforce global and per-user rate limits
        wait_needed = 0.0
        now_mono = time.monotonic()
        if global_delay_sec > 0 and last_global_sent is not None:
            wait_needed = max(wait_needed, global_delay_sec - (now_mono - last_global_sent))
        if per_user_delay_sec > 0 and item.user_id in last_user_sent:
            wait_needed = max(wait_needed, per_user_delay_sec - (now_mono - last_user_sent[item.user_id]))
        if wait_needed > 0:
            await asyncio.sleep(wait_needed)

        text = build_vacancy_dm_text(item.vacancy, expanded=False)
        kb = build_vacancy_dm_keyboard(
            item.delivery_id,
            item.vacancy_id,
            item.vacancy.url,
            expanded=False,
            can_mute_employer=can_mute_employer(item.vacancy),
        )

        async def _send_once() -> None:
            await safe_send_message(
                bot,
                chat_id=item.user_id,
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        try:
            await _send_once()
            sent_ts = time.monotonic()
            last_global_sent = sent_ts
            last_user_sent[item.user_id] = sent_ts
            await storage.mark_delivery_sent(item.delivery_id)
            if item.user_id in sent_today_cache:
                sent_today_cache[item.user_id] += 1
            stats["sent"] += 1
        except TelegramRetryAfter as exc:
            retry_wait = min(max(int(getattr(exc, "retry_after", 1)), 1) + 1, 30)
            logger.warning(
                f"[vacancies] TelegramRetryAfter ({retry_wait}s) for delivery {item.delivery_id} user {item.user_id}"
            )
            await asyncio.sleep(retry_wait)
            try:
                await _send_once()
                sent_ts = time.monotonic()
                last_global_sent = sent_ts
                last_user_sent[item.user_id] = sent_ts
                await storage.mark_delivery_sent(item.delivery_id)
                if item.user_id in sent_today_cache:
                    sent_today_cache[item.user_id] += 1
                stats["sent"] += 1
            except TelegramForbiddenError:
                await storage.update_user_settings(item.user_id, is_active=False)
                await storage.mark_delivery_failed(item.delivery_id, "bot_blocked_by_user")
                stats["blocked"] += 1
            except Exception as retry_exc:
                await storage.mark_delivery_failed(item.delivery_id, str(retry_exc))
                stats["failed"] += 1
        except TelegramForbiddenError:
            logger.info(f"[vacancies] User {item.user_id} blocked the bot; deactivating.")
            await storage.update_user_settings(item.user_id, is_active=False)
            await storage.mark_delivery_failed(item.delivery_id, "bot_blocked_by_user")
            stats["blocked"] += 1
        except Exception as exc:
            logger.warning(f"[vacancies] Failed to deliver {item.delivery_id} to {item.user_id}: {exc}")
            await storage.mark_delivery_failed(item.delivery_id, str(exc))
            stats["failed"] += 1

    return stats
