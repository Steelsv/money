import argparse
import asyncio
import hashlib
import html
import json
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional, Set

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.config import settings
from src.db import get_connection

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
SENT_HASHES_PATH = DATA_DIR / "sent_hashes.json"
RU_FREELANCE_SOURCES = {"fl_ru", "habr_freelance", "weblancer", "kwork", "tg_freelance"}


def load_sent_hashes() -> Set[str]:
    """Load set of already sent url_hashes from data/sent_hashes.json."""
    if not SENT_HASHES_PATH.exists():
        return set()
    try:
        with open(SENT_HASHES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return set(data)
            elif isinstance(data, dict):
                return set(data.keys())
    except Exception as e:
        logger.warning(f"Could not load sent hashes from {SENT_HASHES_PATH}: {e}")
    return set()


def save_sent_hashes(hashes: Set[str]):
    """Save set of sent url_hashes to data/sent_hashes.json."""
    SENT_HASHES_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(SENT_HASHES_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(list(hashes)), f, indent=2)
    except Exception as e:
        logger.error(f"Failed to save sent hashes to {SENT_HASHES_PATH}: {e}")


def build_vibecode_pitch_text(lead: Dict[str, Any]) -> str:
    """Format pitch notification for ADMIN_USER_ID with ready-to-send RU or EN pitch."""
    title = lead.get("title", "Freelance Task")
    source = lead.get("source") or "radar"
    url = lead.get("url", "")
    is_ru = source.lower() in RU_FREELANCE_SOURCES
    budget = lead.get("budget") or ("Договорная" if is_ru else "Negotiable / Market")

    if is_ru:
        pitch_template = (
            f'Здравствуйте! Увидел вашу задачу "{title}" — готов быстро собрать рабочий прототип за 24–48 часов. '
            f"Специализируюсь на Telegram-ботах, парсерах, автоматизации на Python/FastAPI и быстрых MVP. "
            f"Пример живого проекта в продакшене: @EarnWithAlfaBot. Подскажите детали, могу показать черновую демку уже сегодня."
        )
        pitch_label = "📝 <b>Шаблон отклика (RU):</b>"
    else:
        pitch_template = (
            f"Hi! I saw your post regarding \"{title}\" and I'd love to help you build a working prototype within 24-48 hours.\n\n"
            f"I specialize in rapid MVP engineering, Telegram bots, web scrapers, and automated API workflows (FastAPI/Python/AI Agents).\n\n"
            f"Portfolio & live cases:\n"
            f"• Production Telegram Bot: @EarnWithAlfaBot\n"
            f"• Curated Tech Gigs & Contracts: https://steelsv.github.io/money/\n\n"
            f"Let me know if you'd like to see a quick demo or review architecture options."
        )
        pitch_label = "📝 <b>Шаблон питча (English):</b>"

    text = (
        f"🎯 <b>[Vibecoding Opportunity] Новый заказ!</b>\n\n"
        f"💼 <b>Задача:</b> {html.escape(title)}\n"
        f"📡 <b>Источник:</b> {html.escape(source)}\n"
        f"💰 <b>Бюджет:</b> {html.escape(budget)}\n"
        f"🔗 <b>Прямая ссылка:</b>\n{url}\n\n"
        f"{pitch_label}\n"
        f"<code>{html.escape(pitch_template)}</code>"
    )
    return text


def build_teaser_text(lead: Dict[str, Any]) -> str:
    """Format an anonymized teaser for the public channel."""
    title = html.escape(str(lead.get("title") or "Remote Contract"))
    stack = html.escape(str(lead.get("stack") or "General Tech"))
    budget = html.escape(str(lead.get("budget") or "Рыночная ставка"))

    text = (
        f"🔥 <b>Новый B2B-контракт / Проект</b>\n\n"
        f"💼 <b>Позиция:</b> {title}\n"
        f"⚡ <b>Стек:</b> #{stack.replace(', ', ' #')}\n"
        f"💰 <b>Бюджет:</b> {budget}\n"
        f"🔒 <i>Прямые контакты заказчика и ссылка доступны в закрытой базе.</i>\n\n"
        f"👇 Заберите демо-доступ и полный контакт в боте:"
    )
    return text


def build_teaser_keyboard(lead_id: int) -> InlineKeyboardMarkup:
    """Inline button with deep-link to Telegram bot."""
    bot_username = settings.BOT_USERNAME.lstrip("@")
    deep_link = f"https://t.me/{bot_username}?start=lead_{lead_id}"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🎯 Получить контакт лида", url=deep_link))
    return builder.as_markup()


def build_vip_text(lead: Dict[str, Any]) -> str:
    """Format full VIP lead card with direct links."""
    title = html.escape(str(lead.get("title") or "Remote Contract"))
    company = html.escape(str(lead.get("company") or "Прямой заказчик"))
    url = str(lead.get("url") or "")
    stack = html.escape(str(lead.get("stack") or "General Tech"))
    budget = html.escape(str(lead.get("budget") or "Рыночная ставка"))
    source = html.escape(str(lead.get("source") or "radar"))
    raw_content = str(lead.get("raw_content") or "")
    # Truncate raw content for VIP telegram message length limit
    desc = html.escape((raw_content[:450] + "...") if len(raw_content) > 450 else raw_content)

    text = (
        f"💎 <b>[VIP] Эксклюзивный контракт</b>\n\n"
        f"📌 <b>Проект:</b> {title}\n"
        f"🏢 <b>Компания/Заказчик:</b> {company}\n"
        f"🛠 <b>Стек:</b> {stack}\n"
        f"💵 <b>Бюджет:</b> {budget}\n"
        f"📡 <b>Источник:</b> {source}\n\n"
        f"📝 <b>Описание:</b>\n{desc}\n\n"
        f"🔗 <b>Прямая ссылка / Отклик:</b>\n{url}"
    )
    return text


def _resolve_url_hash(lead: Dict[str, Any]) -> str:
    """Return existing url_hash or compute SHA-256 from lead URL."""
    url_hash = lead.get("url_hash")
    if not url_hash and lead.get("url"):
        url_hash = hashlib.sha256(lead["url"].strip().encode("utf-8")).hexdigest()
    return url_hash or ""


def _filter_unsent(rows: List[Any], sent_hashes: Set[str], limit: Optional[int]) -> List[Dict[str, Any]]:
    """Filter out rows already present in sent_hashes BEFORE applying limit."""
    filtered: List[Dict[str, Any]] = []
    for row in rows:
        lead = dict(row)
        url_hash = _resolve_url_hash(lead)
        if url_hash and url_hash in sent_hashes:
            continue
        filtered.append(lead)
        if limit is not None and len(filtered) >= limit:
            break
    return filtered


async def fetch_unposted_leads(
    limit: int = 5,
    sent_hashes: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Fetch unposted English/B2B leads from SQLite database (excludes RU freelance DM-only sources)."""
    hashes = load_sent_hashes() if sent_hashes is None else sent_hashes
    conn = await get_connection()
    try:
        async with conn.execute(
            """
            SELECT id, title, company, url, url_hash, stack, budget, source, raw_content, posted
            FROM leads
            WHERE posted = 0
              AND source NOT IN ('fl_ru', 'habr_freelance', 'weblancer', 'kwork', 'tg_freelance')
            ORDER BY id ASC
            """
        ) as cursor:
            rows = await cursor.fetchall()
            return _filter_unsent(rows, hashes, limit)
    finally:
        await conn.close()


async def fetch_unnotified_vibecode_leads(
    limit: int = 10,
    fl_only: bool = False,
    sent_hashes: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Fetch new vibecoding gigs that haven't been alerted to ADMIN_USER_ID."""
    hashes = load_sent_hashes() if sent_hashes is None else sent_hashes
    conn = await get_connection()
    try:
        source_filter = "AND source IN ('fl_ru', 'tg_freelance')" if fl_only else ""
        async with conn.execute(
            f"""
            SELECT id, title, company, url, url_hash, stack, budget, source, raw_content, is_vibecode_gig
            FROM leads
            WHERE is_vibecode_gig = 1 AND admin_notified = 0 {source_filter}
            ORDER BY id ASC
            """
        ) as cursor:
            rows = await cursor.fetchall()
            return _filter_unsent(rows, hashes, limit)
    finally:
        await conn.close()


async def mark_lead_posted(lead_id: int):
    """Mark lead as posted in SQLite database."""
    conn = await get_connection()
    try:
        await conn.execute("UPDATE leads SET posted = 1 WHERE id = ?", (lead_id,))
        await conn.commit()
    finally:
        await conn.close()


async def mark_lead_admin_notified(lead_id: int):
    """Mark lead as alerted to admin in SQLite database."""
    conn = await get_connection()
    try:
        await conn.execute("UPDATE leads SET admin_notified = 1 WHERE id = ?", (lead_id,))
        await conn.commit()
    finally:
        await conn.close()


async def _send_message_with_retry(bot: Bot, label: str, **kwargs) -> bool:
    """Send Telegram message with single backoff retry on 429 Too Many Requests."""
    for attempt in range(2):
        try:
            await bot.send_message(**kwargs)
            return True
        except TelegramRetryAfter as e:
            if attempt == 0:
                delay = min(max(int(getattr(e, "retry_after", 1)), 1) + 1, 30)
                logger.warning(f"Telegram 429 rate limit on {label}: retrying in {delay}s")
                await asyncio.sleep(delay)
                continue
            logger.error(f"Telegram 429 persisted on {label}: {e}")
            return False
        except Exception as e:
            logger.error(f"Failed to send {label}: {e}")
            return False
    return False


async def publish_leads(dry_run: bool = False, limit: int = 5, fl_only: bool = False):
    """Publish unposted leads to public and VIP channels, and notify admin of vibecode gigs."""
    sent_hashes = load_sent_hashes()
    leads = [] if fl_only else await fetch_unposted_leads(limit=limit, sent_hashes=sent_hashes)
    vibe_leads = (
        await fetch_unnotified_vibecode_leads(limit=10, fl_only=fl_only, sent_hashes=sent_hashes)
        if settings.ADMIN_USER_ID
        else []
    )

    if not leads and not vibe_leads:
        logger.info("No unposted leads or vibecode alerts found.")
        return

    logger.info(f"Found {len(leads)} unposted leads, {len(vibe_leads)} vibecode alerts. Dry-run: {dry_run}")

    bot = None
    if not dry_run:
        bot = Bot(token=settings.BOT_TOKEN)

    try:
        # 1. Notify Admin directly of vibecoding / freelance gigs
        if vibe_leads and settings.ADMIN_USER_ID:
            for vlead in vibe_leads:
                vlead_id = vlead["id"]
                url_hash = vlead.get("url_hash")
                if not url_hash and vlead.get("url"):
                    import hashlib
                    url_hash = hashlib.sha256(vlead["url"].strip().encode("utf-8")).hexdigest()

                if url_hash and url_hash in sent_hashes:
                    logger.info(f"Skipping vibecode lead #{vlead_id} ({url_hash[:8]}): already in sent_hashes")
                    await mark_lead_admin_notified(vlead_id)
                    continue

                pitch_msg = build_vibecode_pitch_text(vlead)
                if dry_run:
                    logger.info(f"[DRY-RUN] Would notify ADMIN ({settings.ADMIN_USER_ID}) of vibecode gig #{vlead_id}")
                    if url_hash:
                        sent_hashes.add(url_hash)
                        save_sent_hashes(sent_hashes)
                    continue

                sent_ok = await _send_message_with_retry(
                    bot,
                    label=f"vibecode gig #{vlead_id} to ADMIN",
                    chat_id=settings.ADMIN_USER_ID,
                    text=pitch_msg,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                if sent_ok:
                    await mark_lead_admin_notified(vlead_id)
                    if url_hash:
                        sent_hashes.add(url_hash)
                        save_sent_hashes(sent_hashes)
                    logger.info(f"Notified ADMIN ({settings.ADMIN_USER_ID}) of vibecode gig #{vlead_id}")
                    await asyncio.sleep(1)

        # 2. Publish regular leads to public and VIP channels
        for lead in leads:
            lead_id = lead["id"]
            if (lead.get("source") or "").lower() in RU_FREELANCE_SOURCES:
                logger.info(f"Skipping RU freelance lead #{lead_id} from public/VIP channels")
                continue

            url_hash = lead.get("url_hash")
            if not url_hash and lead.get("url"):
                import hashlib
                url_hash = hashlib.sha256(lead["url"].strip().encode("utf-8")).hexdigest()

            if url_hash and url_hash in sent_hashes:
                logger.info(f"Skipping lead #{lead_id} ({url_hash[:8]}): already in sent_hashes")
                await mark_lead_posted(lead_id)
                continue

            teaser_text = build_teaser_text(lead)
            teaser_kb = build_teaser_keyboard(lead_id)
            vip_text = build_vip_text(lead)

            if dry_run:
                logger.info(f"[DRY-RUN] Would post teaser for lead #{lead_id} to {settings.PUBLIC_CHANNEL_ID}")
                logger.info(f"[DRY-RUN] Teaser button link: https://t.me/{settings.BOT_USERNAME}?start=lead_{lead_id}")
                logger.info(f"[DRY-RUN] Would post VIP card for lead #{lead_id} to {settings.VIP_CHANNEL_ID}")
                if url_hash:
                    sent_hashes.add(url_hash)
                    save_sent_hashes(sent_hashes)
                continue

            # 1. Post teaser to public channel
            pub_ok = await _send_message_with_retry(
                bot,
                label=f"teaser #{lead_id} to {settings.PUBLIC_CHANNEL_ID}",
                chat_id=settings.PUBLIC_CHANNEL_ID,
                text=teaser_text,
                parse_mode=ParseMode.HTML,
                reply_markup=teaser_kb,
                disable_web_page_preview=True,
            )
            if pub_ok:
                logger.info(f"Published teaser #{lead_id} to {settings.PUBLIC_CHANNEL_ID}")

            # 2. Post full card to VIP channel
            vip_ok = await _send_message_with_retry(
                bot,
                label=f"VIP card #{lead_id} to {settings.VIP_CHANNEL_ID}",
                chat_id=settings.VIP_CHANNEL_ID,
                text=vip_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=False,
            )
            if vip_ok:
                logger.info(f"Published VIP card #{lead_id} to {settings.VIP_CHANNEL_ID}")

            # 3. Mark posted & save hash if either succeeded (prevents duplicate re-posts on partial failure)
            if pub_ok or vip_ok:
                await mark_lead_posted(lead_id)
                if url_hash:
                    sent_hashes.add(url_hash)
                    save_sent_hashes(sent_hashes)
                await asyncio.sleep(1)  # Telegram rate limit safety
    finally:
        if bot:
            await bot.session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publish leads to Telegram channels")
    parser.add_argument("--dry-run", action="store_true", help="Simulate posting without contacting Telegram API")
    parser.add_argument("--limit", type=int, default=5, help="Maximum number of leads to publish per run")
    parser.add_argument("--fl-only", action="store_true", help="Fast radar: notify ADMIN_USER_ID only with FL.ru leads")
    args = parser.parse_args()

    asyncio.run(publish_leads(dry_run=args.dry_run, limit=args.limit, fl_only=args.fl_only))
