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


class VacReportCB(CallbackData, prefix="vac_rep"):
    delivery_id: int
    vacancy_id: int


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


def _format_dm_salary(v: NormalizedVacancy) -> str:
    if v.salary_from is None and v.salary_to is None:
        return "ЗП не указана"
    cur = "₽" if v.currency in ("RUR", "RUB") else html.escape(v.currency or "₽")
    if v.salary_from is not None and v.salary_to is not None:
        if v.salary_from == v.salary_to:
            return f"{v.salary_from:,} {cur}".replace(",", " ")
        return f"{v.salary_from:,}–{v.salary_to:,} {cur}".replace(",", " ")
    if v.salary_from is not None:
        return f"от {v.salary_from:,} {cur}".replace(",", " ")
    return f"до {v.salary_to:,} {cur}".replace(",", " ")


def build_vacancy_dm_text(vacancy: NormalizedVacancy) -> str:
    """Format a safe HTML card for direct-message vacancy delivery."""
    safe_title = html.escape(vacancy.title or "Удалённая вакансия")
    safe_employer = html.escape(vacancy.employer_name or "Работодатель не указан")
    salary_str = _format_dm_salary(vacancy)
    safe_region = html.escape(vacancy.city_or_region or "РФ / Удалённо")

    cats = vacancy.categories or ["other"]
    cat_labels = [html.escape(CATEGORY_LABELS_RU.get(c, c)) for c in cats]
    cats_line = ", ".join(cat_labels)

    raw_desc = (vacancy.description_clean or "").strip()
    if len(raw_desc) > 280:
        snippet = raw_desc[:277].rstrip() + "…"
    else:
        snippet = raw_desc
    safe_snippet = html.escape(snippet)

    if vacancy.has_calls:
        badge_line = "🛡 Анти-развод: чисто · 📞 Возможны звонки"
    elif has_explicit_no_calls_or_sales(vacancy.description_clean):
        badge_line = "🛡 Анти-развод: чисто · 💬 Подтверждено без звонков"
    else:
        badge_line = "🛡 Анти-развод: чисто"

    lines = [
        f"<b>{safe_title}</b>",
        f"🏢 {safe_employer}",
        f"💰 {salary_str}",
        f"📍 {safe_region}",
        f"🏷 {cats_line}",
    ]
    if safe_snippet:
        lines.append(f"\n{safe_snippet}")
    lines.append(f"\n{badge_line}")
    return "\n".join(lines)


def build_vacancy_dm_keyboard(
    delivery_id: int,
    vacancy_id: int,
    url: str,
) -> InlineKeyboardMarkup:
    """Build inline keyboard with Open URL and Scam/Calls report button."""
    builder = InlineKeyboardBuilder()
    buttons = []
    if url:
        buttons.append(InlineKeyboardButton(text="🔗 Открыть вакансию", url=url))
    buttons.append(
        InlineKeyboardButton(
            text="🚩 Звонки / Развод",
            callback_data=VacReportCB(delivery_id=delivery_id, vacancy_id=vacancy_id).pack(),
        )
    )
    builder.row(*buttons)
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

        text = build_vacancy_dm_text(item.vacancy)
        kb = build_vacancy_dm_keyboard(item.delivery_id, item.vacancy_id, item.vacancy.url)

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
