import argparse
import asyncio
import logging
from typing import List, Dict, Any

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.config import settings
from src.db import get_connection

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def build_teaser_text(lead: Dict[str, Any]) -> str:
    """Format an anonymized teaser for the public channel."""
    title = lead.get("title", "Remote Contract")
    stack = lead.get("stack") or "General Tech"
    budget = lead.get("budget") or "Рыночная ставка"
    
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
    title = lead.get("title", "Remote Contract")
    company = lead.get("company") or "Прямой заказчик"
    url = lead.get("url", "")
    stack = lead.get("stack") or "General Tech"
    budget = lead.get("budget") or "Рыночная ставка"
    source = lead.get("source") or "radar"
    raw_content = lead.get("raw_content") or ""
    # Truncate raw content for VIP telegram message length limit
    desc = (raw_content[:450] + "...") if len(raw_content) > 450 else raw_content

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


async def fetch_unposted_leads(limit: int = 5) -> List[Dict[str, Any]]:
    """Fetch unposted leads from SQLite database."""
    conn = await get_connection()
    try:
        async with conn.execute(
            """
            SELECT id, title, company, url, stack, budget, source, raw_content, posted
            FROM leads
            WHERE posted = 0
            ORDER BY id ASC
            LIMIT ?
            """,
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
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


async def publish_leads(dry_run: bool = False, limit: int = 5):
    """Publish unposted leads to public and VIP channels."""
    leads = await fetch_unposted_leads(limit=limit)
    if not leads:
        logger.info("No unposted leads found.")
        return

    logger.info(f"Found {len(leads)} unposted leads to publish. Dry-run: {dry_run}")

    bot = None
    if not dry_run:
        bot = Bot(token=settings.BOT_TOKEN)

    try:
        for lead in leads:
            lead_id = lead["id"]
            teaser_text = build_teaser_text(lead)
            teaser_kb = build_teaser_keyboard(lead_id)
            vip_text = build_vip_text(lead)

            if dry_run:
                logger.info(f"[DRY-RUN] Would post teaser for lead #{lead_id} to {settings.PUBLIC_CHANNEL_ID}")
                logger.info(f"[DRY-RUN] Teaser button link: https://t.me/{settings.BOT_USERNAME}?start=lead_{lead_id}")
                logger.info(f"[DRY-RUN] Would post VIP card for lead #{lead_id} to {settings.VIP_CHANNEL_ID}")
                continue

            try:
                # 1. Post teaser to public channel
                await bot.send_message(
                    chat_id=settings.PUBLIC_CHANNEL_ID,
                    text=teaser_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=teaser_kb,
                    disable_web_page_preview=True,
                )
                logger.info(f"Published teaser #{lead_id} to {settings.PUBLIC_CHANNEL_ID}")

                # 2. Post full card to VIP channel
                await bot.send_message(
                    chat_id=settings.VIP_CHANNEL_ID,
                    text=vip_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=False,
                )
                logger.info(f"Published VIP card #{lead_id} to {settings.VIP_CHANNEL_ID}")

                # 3. Mark posted in DB
                await mark_lead_posted(lead_id)
                await asyncio.sleep(1)  # Telegram rate limit safety
            except Exception as e:
                logger.error(f"Failed to publish lead #{lead_id}: {e}")
    finally:
        if bot:
            await bot.session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publish leads to Telegram channels")
    parser.add_argument("--dry-run", action="store_true", help="Simulate posting without contacting Telegram API")
    parser.add_argument("--limit", type=int, default=5, help="Maximum number of leads to publish per run")
    args = parser.parse_args()

    asyncio.run(publish_leads(dry_run=args.dry_run, limit=args.limit))
