from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import time
from typing import Dict, Optional

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.vacancies.antifraud import has_explicit_no_calls_or_sales
from src.vacancies.models import NormalizedVacancy
from src.vacancies.quality import build_clean_summary, clean_full_description
from src.vacancies.storage import VacancyStorage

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
        return "ЗП не указана"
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
    """Format a clean, scannable HTML card with <blockquote> (compact or expanded) for DM delivery."""
    cats = vacancy.categories or ["other"]
    primary_cat = cats[0]
    cat_emoji = CATEGORY_EMOJIS.get(primary_cat, "💼")

    safe_title = html.escape(vacancy.title or "Удалённая вакансия")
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
        experience_label = "🎓 Без опыта и портфолио"
    elif vacancy.no_experience_ok:
        experience_label = "🎓 Без опыта (портфолио)"
    elif vacancy.experience_level == "junior":
        experience_label = "🌱 Junior"
    elif vacancy.experience_level == "middle_plus":
        experience_label = "📈 С опытом"
    else:
        experience_label = "📌 Опыт не указан"

    quality_line = ""
    if vacancy.quality_score >= 65:
        hl_part = " · ".join(html.escape(h) for h in (vacancy.quality_highlights or [])[:3])
        quality_line = f"⭐ <b>Отличное предложение ({vacancy.quality_score}/100)</b>"
        if hl_part:
            quality_line += f" · {hl_part}"
    elif vacancy.quality_score >= 45 and vacancy.quality_highlights:
        hl_part = " · ".join(html.escape(h) for h in (vacancy.quality_highlights or [])[:3])
        quality_line = f"✨ {hl_part}"
    elif expanded and vacancy.quality_score > 0:
        hl_part = " · ".join(html.escape(h) for h in (vacancy.quality_highlights or [])[:4])
        quality_line = f"⭐ Оценка качества: <b>{vacancy.quality_score}/100</b>"
        if hl_part:
            quality_line += f" · {hl_part}"

    if not expanded:
        summary = (vacancy.summary_clean or "").strip()
        if not summary:
            summary = build_clean_summary(
                vacancy.title or "",
                vacancy.description_clean or "",
                vacancy.employer_name,
            )
        safe_summary = html.escape(summary)

        if vacancy.has_calls:
            trust_badge = "Анти-развод: чисто · 📞 Возможны звонки"
        elif has_explicit_no_calls_or_sales(vacancy.description_clean):
            trust_badge = "Анти-развод: чисто · 💬 Подтверждено без звонков"
        else:
            trust_badge = "Анти-развод: чисто"
        if vacancy.llm_checked:
            trust_badge += " · 🤖 LLM"

        lines = [
            f"<b>{cat_emoji} {safe_title}</b>",
            "",
            f"💰 <b>{salary_str}</b> · 🏢 {employer_or_source}",
            f"🌍 {remote_label} · {experience_label}",
        ]
        if quality_line:
            lines.append(quality_line)
        if safe_summary:
            lines.append(f"\n<blockquote>{safe_summary}</blockquote>")
        lines.append(f"\n🛡 {trust_badge}")
        return "\n".join(lines)

    # Expanded mode
    categories_ru = ", ".join(html.escape(CATEGORY_LABELS_RU.get(c, c)) for c in cats)
    full_clean = clean_full_description(vacancy.description_clean or "", max_len=1800)
    if not full_clean:
        full_clean = (vacancy.summary_clean or "").strip() or "Подробное описание доступно по ссылке."
    safe_full = html.escape(full_clean)

    verdict_ru = {
        "clean": "чисто",
        "suspect": "требует внимания",
        "rejected": "отклонено",
    }.get(vacancy.bait_verdict, vacancy.bait_verdict or "чисто")
    llm_suffix = " · 🤖 LLM" if vacancy.llm_checked else ""
    calls_status = "возможны 📞" if vacancy.has_calls else "не обнаружены ✅"
    sales_status = "возможны 💼" if vacancy.has_sales else "нет ✅"
    portfolio_status = "требуется" if vacancy.requires_portfolio else "не требуется"
    checks_lines = [
        f"• Анти-развод: {verdict_ru} (риск {int(vacancy.bait_score)}/100){llm_suffix}",
        f"• Звонки: {calls_status} · Продажи: {sales_status}",
        f"• Опыт: {experience_label} · Портфолио: {portfolio_status}",
    ]
    if vacancy.quality_highlights:
        hl_text = ", ".join(vacancy.quality_highlights[:4])
        checks_lines.append(f"• Плюсы: {hl_text}")
    safe_checks = html.escape("\n".join(checks_lines))

    lines = [
        f"<b>{cat_emoji} {safe_title}</b>",
        "",
        f"💰 <b>{salary_str}</b> · 🏢 {employer_or_source}",
        f"🌍 {remote_label} · {experience_label}",
        f"📂 Направления: {categories_ru}",
    ]
    if quality_line:
        lines.append(quality_line)
    lines.append(f"\n<b>📋 Описание и условия:</b>\n<blockquote>{safe_full}</blockquote>")
    lines.append(f"\n<b>🛡 Проверка фильтров:</b>\n<blockquote>{safe_checks}</blockquote>")
    return "\n".join(lines)


def build_vacancy_dm_keyboard(
    delivery_id: int,
    vacancy_id: int,
    url: str,
    expanded: bool = False,
    can_mute_employer: bool = True,
) -> InlineKeyboardMarkup:
    """Build interactive inline keyboard with Expand/Collapse, Apply URL, Report, and Mute Employer."""
    builder = InlineKeyboardBuilder()
    row1 = [
        InlineKeyboardButton(
            text="◀️ Свернуть" if expanded else "📖 Подробнее",
            callback_data=VacCardCB(
                action="collapse" if expanded else "expand",
                vacancy_id=vacancy_id,
                delivery_id=delivery_id,
            ).pack(),
        )
    ]
    if url:
        row1.append(InlineKeyboardButton(text="🔗 Откликнуться", url=url))
    builder.row(*row1)

    row2 = [
        InlineKeyboardButton(
            text="🚩 Развод / Звонки",
            callback_data=VacReportCB(delivery_id=delivery_id, vacancy_id=vacancy_id).pack(),
        )
    ]
    if can_mute_employer:
        row2.append(
            InlineKeyboardButton(
                text="🔕 Скрыть компанию",
                callback_data=VacCardCB(
                    action="mute_emp",
                    vacancy_id=vacancy_id,
                    delivery_id=delivery_id,
                ).pack(),
            )
        )
    builder.row(*row2)
    return builder.as_markup()


async def dispatch_pending_deliveries(
    bot: Bot,
    storage: VacancyStorage,
    *,
    limit: int = 50,
    now_utc: Optional[datetime] = None,
    global_delay_sec: float = 0.05,
    per_user_delay_sec: float = 1.0,
) -> Dict[str, int]:
    """Send pending DM deliveries respecting quiet hours and Telegram rate limits."""
    stats: Dict[str, int] = {
        "sent": 0,
        "failed": 0,
        "blocked": 0,
        "quiet_deferred": 0,
    }
    pending = await storage.fetch_pending_deliveries(limit=limit)
    if not pending:
        return stats

    current_utc = now_utc or datetime.now(timezone.utc)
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
            await bot.send_message(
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
