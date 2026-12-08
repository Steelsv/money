import argparse
import asyncio
import hashlib
import html
import json
import logging
import re
from pathlib import Path
from typing import List, Dict, Any, Optional, Set

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from src.config import settings
from src.db import get_connection
from src.icons import (
    ICON_BRIEFCASE,
    ICON_CODE,
    ICON_DOC,
    ICON_LOCK,
    ICON_MONEY,
    ICON_RADAR,
    ICON_TARGET,
    ICON_VIP,
)
from src.ui_icons import btn, ico, safe_send_message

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


def _clean_short_text(raw: str, max_len: int = 180) -> str:
    """Strip HTML tags/entities, collapse whitespace, and truncate cleanly."""
    if not raw:
        return ""
    text = re.sub(r"</?[a-zA-Z][^>]*>", " ", str(raw))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


def _format_radar_source(lead: Dict[str, Any]) -> str:
    """Format source label for admin radar alerts (e.g. reddit (r/forhire))."""
    source_raw = str(lead.get("source") or "radar").strip()
    if source_raw.lower() == "reddit_freelance":
        company = str(lead.get("company") or "").strip()
        sub = ""
        if company.lower().startswith("r/"):
            sub = company
        else:
            m = re.search(r"reddit\.com/(r/[A-Za-z0-9_]+)", str(lead.get("url") or ""), re.IGNORECASE)
            if m:
                sub = m.group(1)
        return f"reddit ({html.escape(sub)})" if sub else "reddit"
    return html.escape(source_raw)


def _get_radar_source_name(lead: Dict[str, Any]) -> str:
    """Return clean human-readable source name without emojis (e.g. Kwork, Reddit, Telegram)."""
    source_raw = str(lead.get("source") or "").strip().lower()
    if source_raw == "kwork":
        return "Kwork"
    if "reddit" in source_raw:
        return "Reddit"
    if source_raw == "tg_freelance" or "telegram" in source_raw or source_raw.startswith("tg_"):
        return "Telegram"
    return html.escape(source_raw.title()) if source_raw else "Фриланс"


def _get_radar_source_badge(lead: Dict[str, Any]) -> str:
    """Return human-readable channel badge for freelance radar source."""
    return f"⚡ Новый заказ · {_get_radar_source_name(lead)}"


def _format_channel_budget(lead: Dict[str, Any]) -> str:
    """Return real budget or 'По договорённости' when unspecified."""
    raw = _clean_short_text(str(lead.get("budget") or ""), max_len=80)
    if not raw or raw.lower() in {
        "договорная",
        "по договорённости",
        "по договоренности",
        "negotiable ($)",
        "negotiable / market",
        "negotiable",
    }:
        return "По договорённости"
    return html.escape(raw)


def _format_kwork_metrics_line(lead: Dict[str, Any]) -> str:
    """Format Kwork buyer statistics line when lead comes from Kwork."""
    if str(lead.get("source") or "").strip().lower() != "kwork":
        return ""
    hire_rate = lead.get("hire_rate")
    projects_count = lead.get("projects_count")
    offers_count = lead.get("offers_count")
    hr_str = "?" if hire_rate is None else html.escape(str(hire_rate))
    pc_str = "?" if projects_count is None else html.escape(str(projects_count))
    oc_str = "?" if offers_count is None else html.escape(str(offers_count))
    return f"\n📊 Нанято: {hr_str}% (проектов: {pc_str}) · Откликов: {oc_str}"


def _strip_contacts_and_links(text: str) -> str:
    """Remove direct URLs, Telegram handles, emails, and phone numbers from teaser fields."""
    if not text:
        return ""
    cleaned = re.sub(r"https?://\S+", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:www\.|t\.me/|telegram\.me/)\S+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "", cleaned)
    cleaned = re.sub(r"(?<!\w)@[A-Za-z0-9_]{3,32}\b", "", cleaned)
    cleaned = re.sub(r"\+?\d[\d\s\-()]{8,}\d", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—,:;|")
    return cleaned


def _format_reddit_meta_line(lead: Dict[str, Any]) -> str:
    """Format subreddit and author metadata line for Reddit leads."""
    if str(lead.get("source") or "").strip().lower() != "reddit_freelance":
        return ""
    parts: List[str] = []
    company = str(lead.get("company") or "").strip()
    if company.lower().startswith("r/"):
        parts.append(html.escape(company))
    else:
        m = re.search(r"reddit\.com/(r/[A-Za-z0-9_]+)", str(lead.get("url") or ""), re.IGNORECASE)
        if m:
            parts.append(html.escape(m.group(1)))
    author = str(lead.get("author") or "").strip()
    if author:
        author_label = author if author.startswith("u/") else f"u/{author}"
        parts.append(html.escape(author_label))
    if not parts:
        return ""
    return f"\n📌 <b>Источник:</b> {' · '.join(parts)}"


def build_radar_vip_text(lead: Dict[str, Any], ai_result: Optional[Any] = None) -> str:
    """Format instant VIP channel card for a freelance radar lead (HTML-escaped).

    When ai_result is provided (v2.4 smart radar), renders the strict monochrome card
    with AI verdict and blockquote summary. When omitted, preserves legacy formatting
    for backwards compatibility.
    """
    title_clean = _clean_short_text(str(lead.get("title") or "Новый заказ"), max_len=140)
    title = html.escape(title_clean or "Новый заказ")
    budget = _format_channel_budget(lead)

    if ai_result is not None:
        source_name = _get_radar_source_name(lead)
        verdict_raw = re.sub(r"\s+", " ", str(getattr(ai_result, "ai_verdict", "") or "Ручная оценка")).strip()[:60]
        verdict = html.escape(verdict_raw or "Ручная оценка")
        summary_src = getattr(ai_result, "summary_ru", "")
        if summary_src:
            summary_clean = re.sub(r"\s+", " ", str(summary_src)).strip()
            if len(summary_clean) > 260:
                summary_clean = summary_clean[:259].rstrip() + "…"
        else:
            summary_clean = _clean_short_text(str(lead.get("raw_content") or ""), max_len=240)
        summary = html.escape(summary_clean)

        lines = [
            f'{ico("bell")} <b>Новый заказ · {source_name}</b>',
            f"<b>{title}</b>",
            f'{ico("money")} Бюджет: <b>{budget}</b>',
            f'{ico("grad")} {verdict}',
        ]
        if str(lead.get("source") or "").strip().lower() == "kwork":
            hr = "?" if lead.get("hire_rate") is None else html.escape(str(lead.get("hire_rate")))
            pc = "?" if lead.get("projects_count") is None else html.escape(str(lead.get("projects_count")))
            oc = "?" if lead.get("offers_count") is None else html.escape(str(lead.get("offers_count")))
            lines.append(f'{ico("stats")} Нанято: {hr}% (проектов: {pc}) · Откликов: {oc}')
        if summary:
            lines.append(f"\n<blockquote>{summary}</blockquote>")
        return "\n".join(lines)

    badge = _get_radar_source_badge(lead)
    metrics_line = _format_kwork_metrics_line(lead) or _format_reddit_meta_line(lead)
    desc_clean = _clean_short_text(str(lead.get("raw_content") or ""), max_len=200)
    desc_block = f"\n\n{html.escape(desc_clean)}" if desc_clean else ""

    return (
        f"{badge}\n\n"
        f"<b>{title}</b>\n"
        f"💰 <b>Бюджет:</b> {budget}"
        f"{metrics_line}"
        f"{desc_block}"
    )


def build_radar_vip_keyboard(
    url: str,
    *,
    use_ui_icons: bool = False,
) -> Optional[InlineKeyboardMarkup]:
    """Build inline keyboard with direct order link for VIP channel."""
    clean_url = (url or "").strip()
    if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
        return None
    builder = InlineKeyboardBuilder()
    if use_ui_icons:
        builder.row(btn("Открыть заказ", icon_key="link", url=clean_url))
    else:
        builder.row(InlineKeyboardButton(text="🔗 Открыть заказ", url=clean_url))
    return builder.as_markup()


def build_radar_public_teaser_text(lead: Dict[str, Any]) -> str:
    """Format delayed public channel teaser without any links, handles, or client contacts."""
    badge = _get_radar_source_badge(lead)
    raw_title = _clean_short_text(str(lead.get("title") or "Новый заказ"), max_len=140)
    safe_title = _strip_contacts_and_links(raw_title) or "Новый фриланс-заказ"
    title = html.escape(safe_title)

    raw_budget = _format_channel_budget(lead)
    safe_budget = _strip_contacts_and_links(html.unescape(raw_budget)) or "По договорённости"
    budget = html.escape(safe_budget)
    metrics_line = _format_kwork_metrics_line(lead)

    return (
        f"{badge}\n\n"
        f"<b>{title}</b>\n"
        f"💰 <b>Бюджет:</b> {budget}"
        f"{metrics_line}\n\n"
        f"⏱ В VIP-канале заказ вышел 20 минут назад с прямой ссылкой."
    )


def build_radar_public_teaser_keyboard() -> InlineKeyboardMarkup:
    """Build inline CTA button pointing to VIP bot deep-link."""
    bot_username = (settings.BOT_USERNAME or "EarnWithAlfaBot").lstrip("@")
    vip_url = f"https://t.me/{bot_username}?start=vip_channel"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🔓 Забрать ссылку и доступ к VIP", url=vip_url))
    return builder.as_markup()


def build_vibecode_pitch_text(lead: Dict[str, Any]) -> str:
    """Format ultra-compact alert card for ADMIN_USER_ID."""
    title = html.escape(_clean_short_text(str(lead.get("title") or "Freelance Task"), max_len=140))
    source_raw = str(lead.get("source") or "radar")
    source_display = _format_radar_source(lead)
    is_ru = source_raw.lower() in RU_FREELANCE_SOURCES
    budget = html.escape(str(lead.get("budget") or ("Договорная" if is_ru else "Negotiable / Market")))
    desc_clean = _clean_short_text(str(lead.get("raw_content") or ""), max_len=400)
    desc = html.escape(desc_clean) if desc_clean else title

    hire_rate = lead.get("hire_rate")
    projects_count = lead.get("projects_count")
    offers_count = lead.get("offers_count")
    if source_raw.lower() == "kwork":
        hr_str = "?" if hire_rate is None else html.escape(str(hire_rate))
        pc_str = "?" if projects_count is None else html.escape(str(projects_count))
        oc_str = "?" if offers_count is None else html.escape(str(offers_count))
        metrics_line = f"\n📊 Нанято: {hr_str}% (проектов: {pc_str}) · Откликов: {oc_str}"
    else:
        metrics_parts: List[str] = []
        if hire_rate is not None and projects_count is not None:
            metrics_parts.append(f"Нанято: {html.escape(str(hire_rate))}% (проектов: {html.escape(str(projects_count))})")
        elif hire_rate is not None:
            metrics_parts.append(f"Нанято: {html.escape(str(hire_rate))}%")
        elif projects_count is not None:
            metrics_parts.append(f"Проектов: {html.escape(str(projects_count))}")
        if offers_count is not None:
            metrics_parts.append(f"Откликов: {html.escape(str(offers_count))}")
        metrics_line = f"\n📊 {' · '.join(metrics_parts)}" if metrics_parts else ""

    return (
        f"{ICON_TARGET} <b>{title}</b>\n"
        f"{ICON_MONEY} {budget}  ·  {ICON_RADAR} {source_display}"
        f"{metrics_line}\n"
        f"{ICON_DOC} {desc}"
    )


def build_admin_alert_keyboard(url: str) -> Optional[InlineKeyboardMarkup]:
    """Inline button with direct link to the freelance order."""
    clean_url = (url or "").strip()
    if not clean_url:
        return None
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="Открыть заказ ↗", url=clean_url))
    return builder.as_markup()


def build_teaser_text(lead: Dict[str, Any]) -> str:
    """Format a compact premium teaser for the public channel."""
    title = html.escape(_clean_short_text(str(lead.get("title") or "Remote Contract"), max_len=140))
    stack = html.escape(str(lead.get("stack") or "General Tech"))
    budget = html.escape(str(lead.get("budget") or "Рыночная ставка"))

    return (
        f"{ICON_RADAR} <b>Новый B2B-контракт</b>\n\n"
        f"{ICON_BRIEFCASE} <b>Позиция:</b> {title}\n"
        f"{ICON_CODE} <b>Стек:</b> #{stack.replace(', ', ' #')}\n"
        f"{ICON_MONEY} <b>Бюджет:</b> {budget}\n\n"
        f"{ICON_LOCK} Прямые контакты заказчика — в закрытой базе. Откройте доступ в боте:"
    )


def build_teaser_keyboard(lead_id: int) -> InlineKeyboardMarkup:
    """Inline button with deep-link to Telegram bot."""
    bot_username = settings.BOT_USERNAME.lstrip("@")
    deep_link = f"https://t.me/{bot_username}?start=lead_{lead_id}"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="Открыть контакт в боте ↗", url=deep_link))
    return builder.as_markup()


def build_vip_text(lead: Dict[str, Any]) -> str:
    """Format clean VIP lead card (link is placed in inline button)."""
    title = html.escape(_clean_short_text(str(lead.get("title") or "Remote Contract"), max_len=160))
    company = html.escape(_clean_short_text(str(lead.get("company") or "Прямой заказчик"), max_len=100))
    stack = html.escape(str(lead.get("stack") or "General Tech"))
    budget = html.escape(str(lead.get("budget") or "Рыночная ставка"))
    source = html.escape(str(lead.get("source") or "radar"))
    desc = html.escape(_clean_short_text(str(lead.get("raw_content") or ""), max_len=450))

    text = (
        f"{ICON_VIP} <b>[VIP] Эксклюзивный контракт</b>\n\n"
        f"{ICON_BRIEFCASE} <b>Проект:</b> {title}  ·  {company}\n"
        f"{ICON_CODE} <b>Стек:</b> {stack}\n"
        f"{ICON_MONEY} <b>Бюджет:</b> {budget}  ·  {source}"
    )
    if desc:
        text += f"\n\n{ICON_DOC} <b>Описание:</b>\n{desc}"
    return text


def build_vip_keyboard(url: str) -> Optional[InlineKeyboardMarkup]:
    """Inline button with direct application link for VIP channel."""
    clean_url = (url or "").strip()
    if not clean_url:
        return None
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="Прямая ссылка / Отклик ↗", url=clean_url))
    return builder.as_markup()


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
        source_filter = "AND source IN ('kwork', 'tg_freelance', 'reddit_freelance')" if fl_only else ""
        async with conn.execute(
            f"""
            SELECT id, title, company, url, url_hash, stack, budget, source, raw_content, is_vibecode_gig,
                   hire_rate, projects_count, offers_count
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


async def _send_message_with_retry(
    bot: Bot,
    label: str,
    error_out: Optional[List[str]] = None,
    **kwargs,
) -> bool:
    """Send Telegram message with single backoff retry on 429 Too Many Requests."""
    for attempt in range(2):
        try:
            await safe_send_message(bot, **kwargs)
            return True
        except TelegramRetryAfter as e:
            if attempt == 0:
                delay = min(max(int(getattr(e, "retry_after", 1)), 1) + 1, 30)
                logger.warning(f"Telegram 429 rate limit on {label}: retrying in {delay}s")
                await asyncio.sleep(delay)
                continue
            logger.error(f"Telegram 429 persisted on {label}: {e}")
            if error_out is not None:
                error_out.append(f"TelegramRetryAfter: {e}"[:200])
            return False
        except Exception as e:
            logger.error(f"Failed to send {label}: {e}")
            if error_out is not None:
                error_out.append(f"{type(e).__name__}: {e}"[:200])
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
                url_hash = _resolve_url_hash(vlead)

                if url_hash and url_hash in sent_hashes:
                    logger.info(f"Skipping vibecode lead #{vlead_id} ({url_hash[:8]}): already in sent_hashes")
                    await mark_lead_admin_notified(vlead_id)
                    continue

                pitch_msg = build_vibecode_pitch_text(vlead)
                admin_kb = build_admin_alert_keyboard(vlead.get("url", ""))
                if dry_run:
                    logger.info(f"[DRY-RUN] Would notify ADMIN ({settings.ADMIN_USER_ID}) of vibecode gig #{vlead_id}")
                    if url_hash:
                        sent_hashes.add(url_hash)
                        save_sent_hashes(sent_hashes)
                    continue

                send_kwargs = dict(
                    chat_id=settings.ADMIN_USER_ID,
                    text=pitch_msg,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                if admin_kb is not None:
                    send_kwargs["reply_markup"] = admin_kb

                sent_ok = await _send_message_with_retry(
                    bot,
                    label=f"vibecode gig #{vlead_id} to ADMIN",
                    **send_kwargs,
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

            url_hash = _resolve_url_hash(lead)

            if url_hash and url_hash in sent_hashes:
                logger.info(f"Skipping lead #{lead_id} ({url_hash[:8]}): already in sent_hashes")
                await mark_lead_posted(lead_id)
                continue

            teaser_text = build_teaser_text(lead)
            teaser_kb = build_teaser_keyboard(lead_id)
            vip_text = build_vip_text(lead)
            vip_kb = build_vip_keyboard(lead.get("url", ""))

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
            vip_kwargs = dict(
                chat_id=settings.VIP_CHANNEL_ID,
                text=vip_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            if vip_kb is not None:
                vip_kwargs["reply_markup"] = vip_kb

            vip_ok = await _send_message_with_retry(
                bot,
                label=f"VIP card #{lead_id} to {settings.VIP_CHANNEL_ID}",
                **vip_kwargs,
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
    parser.add_argument("--fl-only", action="store_true", help="Fast radar: notify ADMIN_USER_ID only with Kwork & Telegram leads")
    args = parser.parse_args()

    asyncio.run(publish_leads(dry_run=args.dry_run, limit=args.limit, fl_only=args.fl_only))
