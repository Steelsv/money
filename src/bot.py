import asyncio
import hmac
import html
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Set

import httpx

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import (
    Message,
    PreCheckoutQuery,
    LabeledPrice,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    Update,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from fastapi import FastAPI, Header, HTTPException, Request, Response, status

from src.config import settings
from src.db import get_connection, init_db
from src.fl_ai import analyze_freelance_lead
from src.icons import (
    ICON_BOT,
    ICON_BRIEFCASE,
    ICON_CHECK,
    ICON_CODE,
    ICON_DOC,
    ICON_FILE,
    ICON_LINK,
    ICON_MONEY,
    ICON_SUB,
)
from src.ui_icons import btn, ico, safe_answer
from src.publisher import (
    _send_message_with_retry,
    build_admin_alert_keyboard,
    build_radar_public_teaser_keyboard,
    build_radar_public_teaser_text,
    build_radar_vip_keyboard,
    build_radar_vip_text,
    build_vibecode_pitch_text,
    load_sent_hashes,
    save_sent_hashes,
)
from src.scraper import (
    SEED_LEADS,
    compute_fl_content_hash,
    compute_url_hash,
    fetch_kwork,
    fetch_reddit_freelance,
    fetch_telegram_public_channels,
    get_or_build_leads_csv,
    save_leads_to_db,
)
from src.vacancies import (
    FL_LLM_DAILY_QUOTA,
    LLM_DAILY_QUOTA,
    PostgresVacancyStorage,
    VACANCY_STATS,
    evaluate_user_access,
    get_vacancy_storage,
    set_vacancy_storage,
    vacancies_router,
    vacancy_dispatch_loop,
    vacancy_ingest_loop,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

MAX_SEEN_IDS = 5000
RADAR_HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
PUBLIC_DELAY_SEC = 1200
_PLACEHOLDER_CHANNEL_IDS = {"", "@your_public_channel", "-1001234567890"}
_PUBLIC_DELAYED_TASKS: Set[asyncio.Task] = set()
_RADAR_STATS: Dict[str, Any] = {
    "started_at": datetime.now(timezone.utc),
    "last_run_at": None,
    "cycles": 0,
    "seen_count": 0,
    "vip_sent": 0,
    "skipped_seen": 0,
    "last_publish_error": None,
    "sources": {
        "kwork": {"raw": 0, "passed": 0, "count": 0, "status": "pending"},
        "tg": {"raw": 0, "passed": 0, "count": 0, "status": "pending"},
        "reddit": {"raw": 0, "passed": 0, "count": 0, "status": "pending"},
    },
}

# Aiogram setup
bot = Bot(token=settings.BOT_TOKEN)
dp = Dispatcher()
dp.include_router(vacancies_router)


def get_user_lang(from_user) -> str:
    """Detect language from user object: 'ru' if Russian, otherwise 'en'."""
    if from_user and getattr(from_user, "language_code", None):
        if str(from_user.language_code).lower().startswith("ru"):
            return "ru"
    return "en"


# ---------------- Keyboards ----------------
def get_main_menu_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if lang == "ru":
        sub_text = f"Подписка VIP ({settings.STARS_PRICE_SUB} Stars)"
        csv_text = f"Полная база CSV ({settings.STARS_PRICE_CSV} Stars)"
        channel_text = "Публичный радар"
    else:
        sub_text = f"VIP Subscription ({settings.STARS_PRICE_SUB} Stars)"
        csv_text = f"Full CSV Database ({settings.STARS_PRICE_CSV} Stars)"
        channel_text = "Public Radar"

    builder.row(btn(sub_text, "star", callback_data="buy_sub"))
    builder.row(btn(csv_text, "folder", callback_data="buy_csv"))
    builder.row(
        btn(
            channel_text,
            "channel",
            url=f"https://t.me/{settings.PUBLIC_CHANNEL_ID.lstrip('@')}",
        )
    )
    return builder.as_markup()


# ---------------- DB Helpers ----------------
async def record_payment(
    user_id: int,
    charge_id: str,
    payment_type: str,
    amount: int,
    days_valid: Optional[int] = None,
    currency: str = "XTR",
    status: str = "completed",
    record_postgres: bool = True,
):
    """Save successful payment into SQLite and Postgres (when configured)."""
    await init_db()
    expires_at = None
    if days_valid:
        expires_at = (datetime.now(timezone.utc) + timedelta(days=days_valid)).isoformat()

    conn = await get_connection()
    try:
        await conn.execute(
            """
            INSERT OR IGNORE INTO payments (user_id, charge_id, payment_type, amount, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, charge_id, payment_type, amount, expires_at),
        )
        await conn.commit()
    finally:
        await conn.close()

    if record_postgres:
        v_storage = get_vacancy_storage()
        if v_storage is not None:
            try:
                await v_storage.record_fl_payment(
                    user_id=user_id,
                    payload=payment_type,
                    amount=amount,
                    currency=currency,
                    status=status,
                )
            except Exception as exc:
                logger.warning(f"[payments] Failed to persist fl_payment in Postgres: {exc}")


async def get_lead_by_id(lead_id: int):
    """Fetch non-RU lead details by id (safe on cold-start ephemeral DB)."""
    await init_db()
    conn = await get_connection()
    try:
        async with conn.execute(
            """
            SELECT id, title, company, url, stack, budget, source, raw_content
            FROM leads
            WHERE id = ?
              AND source NOT IN ('fl_ru', 'habr_freelance', 'weblancer', 'kwork', 'tg_freelance')
            """,
            (lead_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None
    finally:
        await conn.close()


async def get_fallback_demo_lead():
    """Return a fresh demo lead from DB/cache when local DB is empty or requested ID is absent."""
    try:
        await get_or_build_leads_csv()
        conn = await get_connection()
        try:
            async with conn.execute(
                """
                SELECT id, title, company, url, stack, budget, source, raw_content
                FROM leads
                WHERE source NOT IN ('fl_ru', 'habr_freelance', 'weblancer', 'kwork', 'tg_freelance')
                ORDER BY id DESC
                LIMIT 1
                """
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    return dict(row)
        finally:
            await conn.close()
    except Exception as e:
        logger.warning(f"Fallback demo lead DB lookup failed: {e}")
    return dict(SEED_LEADS[0]) if SEED_LEADS else None


def _build_welcome_text(user_name: str, lang: str = "ru") -> str:
    """Build standard /start welcome message in RU or EN."""
    if lang == "ru":
        return (
            f"{ico('bell')} Привет, {user_name}!\n\n"
            f"Это <b>Lead Radar</b> — радар высокооплачиваемых удаленных B2B-контрактов, грантов и IT-заказов.\n\n"
            f"Мы парсим и фильтруем вакансии и прямые лиды из закрытых источников, Hacker News, Remotive и агрегаторов.\n\n"
            f"<b>Что доступно:</b>\n"
            f"{ico('star')} <b>VIP-канал (30 дней)</b> — моментальные уведомления о новых заказах с прямыми контактами ({settings.STARS_PRICE_SUB} Stars).\n"
            f"{ico('folder')} <b>Полная база CSV</b> — выгрузка актуальных лидов за последние 30 дней ({settings.STARS_PRICE_CSV} Stars).\n\n"
            f"Выберите действие ниже:"
        )
    return (
        f"{ico('bell')} Hello, {user_name}!\n\n"
        f"This is <b>Lead Radar</b> — high-paying remote B2B contracts, freelance gigs, and tech projects.\n\n"
        f"We aggregate and filter direct leads from Hacker News, Remotive, Reddit, and global tech boards.\n\n"
        f"<b>Available options:</b>\n"
        f"{ico('star')} <b>VIP Channel (30 days)</b> — instant alerts for new gigs with direct client contacts ({settings.STARS_PRICE_SUB} Stars).\n"
        f"{ico('folder')} <b>Full CSV Database</b> — export of verified leads for the last 30 days ({settings.STARS_PRICE_CSV} Stars).\n\n"
        f"Select an option below:"
    )


def get_vip_offer_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    """Inline keyboard for /start vip_channel offer screen."""
    builder = InlineKeyboardBuilder()
    if lang == "ru":
        pay_text = f"Оплатить VIP ({settings.STARS_PRICE_SUB} Stars)"
        back_text = "В главное меню"
    else:
        pay_text = f"Subscribe VIP ({settings.STARS_PRICE_SUB} Stars)"
        back_text = "Main Menu"
    builder.row(btn(pay_text, "star", callback_data="buy_sub"))
    builder.row(btn(back_text, "back", callback_data="main_menu"))
    return builder.as_markup()


# ---------------- Handlers ----------------
@dp.message(CommandStart())
async def handle_start(message: Message, command: CommandObject):
    """Handle /start with optional deep-link payload (e.g. lead_12, vip_channel)."""
    args = command.args
    lang = get_user_lang(message.from_user)
    default_name = "друг" if lang == "ru" else "friend"
    user_name = html.escape(
        message.from_user.first_name if (message.from_user and message.from_user.first_name) else default_name
    )

    # Auto-approve preapproved @username for the vacancies module on /start
    vac_storage = get_vacancy_storage()
    if (
        settings.VACANCY_MODULE_ENABLED
        and vac_storage is not None
        and message.from_user
        and getattr(message.from_user, "username", None)
    ):
        try:
            if await vac_storage.is_preapproved_username(message.from_user.username):
                full_name = getattr(message.from_user, "full_name", None) or getattr(
                    message.from_user, "first_name", ""
                )
                await evaluate_user_access(
                    storage=vac_storage,
                    telegram_id=message.from_user.id,
                    username=message.from_user.username,
                    full_name=full_name,
                    admin_user_id=settings.ADMIN_USER_ID,
                )
        except Exception as e:
            logger.warning(f"[vacancies] Auto-approve on /start failed: {e}")

    if args and args.strip().lower() == "jobs":
        from src.vacancies.router import handle_jobs

        await handle_jobs(message)
        return

    if args and args.strip() == "vip_channel":
        if lang == "ru":
            vip_text = (
                f"{ico('star')} <b>VIP-доступ Lead Radar (30 дней)</b>\n\n"
                f"Заказы с <b>Kwork</b> (фильтр по % найма и откликам), <b>Reddit</b> и <b>ТГ-каналов</b> "
                f"приходят в VIP <b>мгновенно и с прямыми ссылками</b> — на 20 минут раньше паблика.\n\n"
                f"Оформите подписку за <b>{settings.STARS_PRICE_SUB} Stars</b> и забирайте заказы первыми:"
            )
        else:
            vip_text = (
                f"{ico('star')} <b>Lead Radar VIP Access (30 days)</b>\n\n"
                f"Orders from <b>Kwork</b> (filtered by hire rate &amp; bids), <b>Reddit</b>, and <b>TG channels</b> "
                f"arrive in VIP <b>instantly with direct links</b> — 20 minutes before the public channel.\n\n"
                f"Subscribe for <b>{settings.STARS_PRICE_SUB} Stars</b> to catch leads first:"
            )
        await safe_answer(message, vip_text, parse_mode=ParseMode.HTML, reply_markup=get_vip_offer_keyboard(lang))
        return

    if args and args.startswith("lead_"):
        try:
            lead_id = int(args.replace("lead_", ""))
            lead = await get_lead_by_id(lead_id)
            is_fallback = False
            if not lead:
                lead = await get_fallback_demo_lead()
                is_fallback = True
            if lead:
                title = html.escape(str(lead.get("title") or ""))
                budget = html.escape(str(lead.get("budget") or ("По договоренности" if lang == "ru" else "Negotiable")))
                stack = html.escape(str(lead.get("stack") or ""))
                url = html.escape(str(lead.get("url") or ""))
                default_company = "Прямой работодатель" if lang == "ru" else "Direct Employer"
                company = html.escape(str(lead.get("company") or default_company))
                desc = html.escape(str(lead.get("raw_content") or "")[:300])

                if lang == "ru":
                    header = (
                        f"{ICON_BOT} <b>Свежий демо-лид из базы Lead Radar:</b>\n\n"
                        if is_fallback
                        else f"{ICON_BOT} <b>Бесплатный демо-доступ к лиду #{lead_id}:</b>\n\n"
                    )
                    text = (
                        f"{header}"
                        f"{ICON_BRIEFCASE} <b>{title}</b>  ·  {company}\n"
                        f"{ICON_CODE} <b>Стек:</b> {stack}\n"
                        f"{ICON_MONEY} <b>Бюджет:</b> {budget}\n\n"
                        f"{ICON_DOC} <b>Описание:</b> {desc}...\n\n"
                        f"{ICON_LINK} <b>Прямой контакт:</b> {url}\n\n"
                        f"{ICON_SUB} <i>В закрытом VIP-канале ежедневно публикуются десятки таких заказов с проверенными прямыми контактами!</i>"
                    )
                else:
                    header = (
                        f"{ICON_BOT} <b>Fresh demo lead from Lead Radar:</b>\n\n"
                        if is_fallback
                        else f"{ICON_BOT} <b>Free demo access to lead #{lead_id}:</b>\n\n"
                    )
                    text = (
                        f"{header}"
                        f"{ICON_BRIEFCASE} <b>{title}</b>  ·  {company}\n"
                        f"{ICON_CODE} <b>Stack:</b> {stack}\n"
                        f"{ICON_MONEY} <b>Budget:</b> {budget}\n\n"
                        f"{ICON_DOC} <b>Description:</b> {desc}...\n\n"
                        f"{ICON_LINK} <b>Direct Contact:</b> {url}\n\n"
                        f"{ICON_SUB} <i>Dozens of verified gigs with direct client contacts are posted daily in the VIP channel!</i>"
                    )
                await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=get_main_menu_keyboard(lang))
                return
        except Exception as e:
            logger.warning(f"Error handling deep link {args}: {e}")

    welcome_text = _build_welcome_text(user_name, lang)
    await safe_answer(message, welcome_text, parse_mode=ParseMode.HTML, reply_markup=get_main_menu_keyboard(lang))


@dp.message(Command("terms"))
async def handle_terms(message: Message):
    """Handle /terms command (Terms of Service for Telegram Stars compliance)."""
    lang = get_user_lang(message.from_user)
    if lang == "ru":
        terms_text = (
            "📄 <b>Условия предоставления услуг (Terms of Service)</b>\n\n"
            "1. <b>Предмет:</b> Сервис Lead Radar предоставляет информационный доступ к базе удаленных вакансий, B2B-контрактов и заказов.\n"
            "2. <b>Оплата:</b> Оплата производится цифровой валютой Telegram Stars (XTR).\n"
            "3. <b>Доступ:</b> После подтверждения оплаты цифровой доступ в приватный VIP-канал и/или файл базы данных CSV предоставляется автоматически и моментально.\n"
            "4. <b>Возвраты:</b> В силу цифровой природы продукта возврат осуществляется в соответствии с правилами платформы Telegram.\n"
            "5. <b>Поддержка:</b> По всем вопросам обращайтесь через команду /paysupport."
        )
    else:
        terms_text = (
            "📄 <b>Terms of Service</b>\n\n"
            "1. <b>Subject:</b> Lead Radar provides digital information access to remote vacancies, B2B contracts, and IT gigs.\n"
            "2. <b>Payment:</b> Payments are processed in Telegram Stars (XTR) digital currency.\n"
            "3. <b>Access:</b> Digital access to the private VIP channel and/or CSV database export is granted automatically and instantly upon payment confirmation.\n"
            "4. <b>Refunds:</b> Due to the digital nature of goods, refunds are handled according to Telegram platform policies.\n"
            "5. <b>Support:</b> For any inquiries, contact support using /paysupport."
        )
    await message.answer(terms_text, parse_mode=ParseMode.HTML)


@dp.message(Command("paysupport"))
async def handle_paysupport(message: Message):
    """Handle /paysupport command (Customer support for payments)."""
    lang = get_user_lang(message.from_user)
    if lang == "ru":
        support_text = (
            "🛠 <b>Поддержка по оплатам (Payment Support)</b>\n\n"
            "Если у вас возникли вопросы по списанию Telegram Stars или выдаче доступа:\n"
            "• Напишите администратору: @dopetrovichmoney\n"
            "• Укажите ID вашего платежа (charge_id) и ваш Telegram ID.\n"
            "Мы оперативно поможем решить любую проблему!"
        )
    else:
        support_text = (
            "🛠 <b>Payment Support</b>\n\n"
            "If you have questions regarding Telegram Stars charges or access delivery:\n"
            "• Contact administrator: @dopetrovichmoney\n"
            "• Provide your payment charge_id and your Telegram ID.\n"
            "We will resolve any issue promptly!"
        )
    await message.answer(support_text, parse_mode=ParseMode.HTML)


def _is_valid_vac_pro_payload(payload: str) -> bool:
    if not payload or not payload.startswith("vac_pro:"):
        return False
    parts = payload.split(":")
    return len(parts) == 3 and parts[0] == "vac_pro" and parts[1].isdigit() and parts[2].isdigit()


def get_expected_price(payload: str) -> Optional[int]:
    """Return expected price in Stars based on exact invoice payload, or None if invalid/disallowed."""
    if payload == "sub_vip_30d":
        return settings.STARS_PRICE_SUB
    if payload == "export_csv_leads":
        return settings.STARS_PRICE_CSV
    if payload == "test_full_access_1star" and settings.ENABLE_TEST_INVOICE:
        return 1
    if _is_valid_vac_pro_payload(payload):
        return max(1, int(settings.VACANCY_PRO_PRICE_XTR))
    return None


# ---------------- Callbacks & Invoices ----------------
@dp.message(Command("test_invoice"))
async def handle_test_invoice(message: Message):
    """Admin command to test full Stars payment cycle (1 Star). Disabled by default."""
    user_id = message.from_user.id if message.from_user else 0
    if not settings.ADMIN_USER_ID or user_id != settings.ADMIN_USER_ID:
        return

    if not settings.ENABLE_TEST_INVOICE:
        await message.answer("⛔ Тестовые инвойсы отключены в продакшене.")
        return

    await message.answer_invoice(
        title="Тестовый заказ Lead Radar (1 Star)",
        description="Тестирование полного цикла оплаты: запись в БД, сервисный лог, VIP инвайт-ссылка и выгрузка CSV базы.",
        payload="test_full_access_1star",
        currency="XTR",
        prices=[LabeledPrice(label="Тестовый доступ", amount=1)],
        provider_token="",  # Required empty for Telegram Stars
    )


@dp.callback_query(F.data == "main_menu")
async def process_main_menu(callback):
    """Return user to the main menu."""
    lang = get_user_lang(callback.from_user)
    default_name = "друг" if lang == "ru" else "friend"
    user_name = html.escape(
        callback.from_user.first_name if (callback.from_user and callback.from_user.first_name) else default_name
    )
    await callback.message.answer(
        _build_welcome_text(user_name, lang),
        parse_mode=ParseMode.HTML,
        reply_markup=get_main_menu_keyboard(lang),
    )
    await callback.answer()


@dp.message(Command("status"))
async def handle_status(message: Message):
    """Admin-only radar status summary."""
    user_id = message.from_user.id if message.from_user else 0
    if not settings.ADMIN_USER_ID or user_id != settings.ADMIN_USER_ID:
        return

    now = datetime.now(timezone.utc)
    started_at = _RADAR_STATS.get("started_at") or now
    uptime_sec = max(0, int((now - started_at).total_seconds()))
    hours, rem = divmod(uptime_sec, 3600)
    minutes, seconds = divmod(rem, 60)

    last_run_at = _RADAR_STATS.get("last_run_at")
    last_run_str = last_run_at.strftime("%H:%M:%S UTC") if last_run_at else "—"
    sources = _RADAR_STATS.get("sources", {})

    def _fmt_source(key: str, label: str) -> str:
        info = sources.get(key, {})
        st = html.escape(str(info.get("status", "pending")))
        raw = info.get("raw", info.get("count", 0))
        passed = info.get("passed", info.get("count", 0))
        return f"• {label}: <b>{st}</b> (raw: {raw} → passed: {passed})"

    last_err = _RADAR_STATS.get("last_publish_error")
    err_line = html.escape(str(last_err)) if last_err else "нет"

    text = (
        f"📡 <b>Lead Radar Status</b>\n\n"
        f"⏱ <b>Аптайм:</b> {hours}h {minutes:02d}m {seconds:02d}s\n"
        f"🔄 <b>Циклов радара:</b> {_RADAR_STATS.get('cycles', 0)} (последний: {last_run_str})\n"
        f"🧠 <b>seen_ids:</b> {_RADAR_STATS.get('seen_count', 0)}\n"
        f"📨 <b>Отправлено в VIP:</b> {_RADAR_STATS.get('vip_sent', 0)}\n"
        f"⏭ <b>Пропущено (seen):</b> {_RADAR_STATS.get('skipped_seen', 0)}\n"
        f"⏳ <b>Отложенных постов в паблик:</b> {len(_PUBLIC_DELAYED_TASKS)}\n"
        f"⚠️ <b>Ошибка публикации:</b> {err_line}\n\n"
        f"<b>Источники:</b>\n"
        f"{_fmt_source('kwork', 'Kwork')}\n"
        f"{_fmt_source('tg', 'TG')}\n"
        f"{_fmt_source('reddit', 'Reddit')}"
    )
    if settings.VACANCY_MODULE_ENABLED and get_vacancy_storage() is not None:
        text += (
            f"\n\n💼 <b>Vacancies:</b> clean {VACANCY_STATS.get('clean', 0)}, "
            f"enqueued {VACANCY_STATS.get('enqueued', 0)}, "
            f"sent {VACANCY_STATS.get('dm_sent_total', 0)}\n"
            f"• циклов: {VACANCY_STATS.get('cycles_total', 0)}, "
            f"тишина: {VACANCY_STATS.get('dm_quiet_deferred', 0)}"
        )
    await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(Command("peek_reddit"))
async def handle_peek_reddit(message: Message):
    """Admin-only command: fetch up to 3 latest filtered Reddit leads and render them to current chat."""
    user_id = message.from_user.id if message.from_user else 0
    if not settings.ADMIN_USER_ID or user_id != settings.ADMIN_USER_ID:
        return

    stats: Dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=RADAR_HTTP_TIMEOUT) as client:
            leads = await fetch_reddit_freelance(client, stats_out=stats)
    except Exception as e:
        await message.answer(f"❌ Ошибка запроса Reddit: {html.escape(str(e))}", parse_mode=ParseMode.HTML)
        return

    status_str = html.escape(str(stats.get("status", "unknown")))
    raw_cnt = stats.get("raw", 0)
    passed_cnt = stats.get("passed", len(leads))

    if not leads:
        await message.answer(
            f"🔎 <b>Reddit Peek:</b> 0 лидов (status: {status_str}, raw: {raw_cnt} → passed: {passed_cnt})",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.answer(
        f"🔎 <b>Reddit Peek:</b> {status_str} (raw: {raw_cnt} → passed: {passed_cnt}), показываю {min(3, len(leads))}:",
        parse_mode=ParseMode.HTML,
    )
    for lead in leads[:3]:
        try:
            card_text = build_radar_vip_text(lead)
            card_kb = build_radar_vip_keyboard(lead.get("url", ""))
            kwargs: Dict[str, Any] = dict(
                text=card_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            if card_kb is not None:
                kwargs["reply_markup"] = card_kb
            await message.answer(**kwargs)
        except Exception as e:
            await message.answer(f"❌ Ошибка отправки карточки: {e}")


@dp.callback_query(F.data == "buy_sub")
async def process_buy_sub(callback):
    """Send invoice for VIP subscription via Telegram Stars."""
    lang = get_user_lang(callback.from_user)
    if lang == "ru":
        title = "VIP Подписка Lead Radar (30 дней)"
        description = "Доступ в закрытый VIP-канал с полными контактами заказчиков и мгновенными уведомлениями."
        label = "Подписка на 30 дней"
    else:
        title = "Lead Radar VIP Subscription (30 days)"
        description = "Access to the private VIP channel with verified client contacts and instant alerts."
        label = "30-day VIP Subscription"

    await callback.message.answer_invoice(
        title=title,
        description=description,
        payload="sub_vip_30d",
        currency="XTR",
        prices=[LabeledPrice(label=label, amount=settings.STARS_PRICE_SUB)],
        provider_token="",  # Required empty for Telegram Stars
    )
    await callback.answer()


@dp.callback_query(F.data == "buy_csv")
async def process_buy_csv(callback):
    """Send invoice for latest CSV database export."""
    lang = get_user_lang(callback.from_user)
    if lang == "ru":
        title = "Выгрузка полной базы лидов (CSV)"
        description = "Свежий срез сотен верифицированных контрактов и прямых контактов в формате CSV."
        label = "База лидов CSV"
    else:
        title = "Full Leads Database Export (CSV)"
        description = "Fresh export of hundreds of verified contracts and direct contacts in CSV format."
        label = "Leads Database CSV"

    await callback.message.answer_invoice(
        title=title,
        description=description,
        payload="export_csv_leads",
        currency="XTR",
        prices=[LabeledPrice(label=label, amount=settings.STARS_PRICE_CSV)],
        provider_token="",  # Required empty for Telegram Stars
    )
    await callback.answer()


# ---------------- Telegram Stars PreCheckout & Success ----------------
@dp.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    """Approve checkout within 10-second limit with strict currency and price validation."""
    payload = pre_checkout_query.invoice_payload or ""
    currency = pre_checkout_query.currency
    amount = pre_checkout_query.total_amount
    user_id = pre_checkout_query.from_user.id if pre_checkout_query.from_user else 0

    logger.info(f"PreCheckoutQuery received from user {user_id}, payload: {payload}, currency: {currency}, amount: {amount}")

    expected_price = get_expected_price(payload)
    if currency != "XTR" or expected_price is None or amount < expected_price:
        logger.warning(
            f"PreCheckoutQuery validation rejected for user {user_id}: "
            f"currency={currency}, amount={amount}, expected={expected_price}, payload={payload}"
        )
        await pre_checkout_query.answer(
            ok=False,
            error_message="Ошибка валидации платежа: неверная валюта или сумма.",
        )
        return

    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: Message):
    """Process payment, grant VIP invite link, send leads CSV, and emit audit log."""
    payment = message.successful_payment
    charge_id = payment.telegram_payment_charge_id
    payload = payment.invoice_payload or ""
    amount = payment.total_amount
    currency = payment.currency
    user_id = message.from_user.id if message.from_user else 0
    lang = get_user_lang(message.from_user)

    logger.info(f"Successful payment! User: {user_id}, Charge: {charge_id}, Amount: {amount} {currency}, Payload: {payload}")

    expected_price = get_expected_price(payload)
    if currency != "XTR" or expected_price is None or amount < expected_price:
        logger.error(
            f"SECURITY ALERT: Rejected invalid payment from user {user_id}: "
            f"currency={currency}, amount={amount}, expected={expected_price}, payload={payload}, charge_id={charge_id}"
        )
        err_msg = (
            "❌ Ошибка валидации платежа: сумма или валюта не соответствуют тарифу. Обратитесь в /paysupport."
            if lang == "ru"
            else "❌ Payment validation error: invalid amount or currency. Please contact /paysupport."
        )
        await message.answer(err_msg, parse_mode=ParseMode.HTML)
        return

    # Handle Vacancy Pro subscription (vac_pro:<telegram_id>:<ts>) independently from freelance VIP/CSV
    if _is_valid_vac_pro_payload(payload):
        pro_days = max(1, int(settings.VACANCY_PRO_DAYS))
        v_storage = get_vacancy_storage()
        updated_vac_user = None
        if v_storage is not None and hasattr(v_storage, "activate_vacancy_pro_plan"):
            updated_vac_user = await v_storage.activate_vacancy_pro_plan(
                telegram_id=user_id,
                days=pro_days,
                payment_payload=payload,
                amount_xtr=amount,
            )
            await record_payment(
                user_id=user_id,
                charge_id=charge_id,
                payment_type=payload,
                amount=amount,
                days_valid=pro_days,
                currency=currency,
                status="completed",
                record_postgres=False,
            )
        else:
            await record_payment(
                user_id=user_id,
                charge_id=charge_id,
                payment_type=payload,
                amount=amount,
                days_valid=pro_days,
                currency=currency,
                status="completed",
                record_postgres=True,
            )

        log_chat_id = settings.ADMIN_LOG_CHAT_ID or settings.ADMIN_USER_ID
        if (
            log_chat_id
            and str(log_chat_id) != str(settings.VIP_CHANNEL_ID)
            and str(log_chat_id) != str(settings.PUBLIC_CHANNEL_ID)
        ):
            exp_note = (
                updated_vac_user.plan_expires_at.strftime("%d.%m.%Y")
                if (updated_vac_user and updated_vac_user.plan_expires_at)
                else f"+{pro_days}d"
            )
            log_text = (
                f"🧾 <b>Новая оплата Telegram Stars (Вакансии Pro):</b>\n"
                f"• <b>User ID:</b> <code>{user_id}</code>\n"
                f"• <b>Payload:</b> <code>{html.escape(str(payload))}</code>\n"
                f"• <b>Сумма:</b> <code>{amount} {html.escape(str(currency))}</code>\n"
                f"• <b>Действует до:</b> <code>{exp_note}</code>\n"
                f"• <b>Charge ID:</b> <code>{html.escape(str(charge_id))}</code>"
            )
            try:
                await bot.send_message(
                    chat_id=log_chat_id,
                    text=log_text,
                    parse_mode=ParseMode.HTML,
                )
            except Exception as e:
                logger.error(f"Failed to send vac_pro payment audit log to {log_chat_id}: {e}")

        exp_str = (
            updated_vac_user.plan_expires_at.strftime("%d.%m.%Y")
            if (updated_vac_user and updated_vac_user.plan_expires_at)
            else f"+{pro_days} дн."
        )
        confirm_msg = (
            f"✓ <b>Подписка Pro на радар вакансий активирована!</b>\n\n"
            f"• Оплачено: <b>{amount} Stars</b>\n"
            f"• Активна до: <b>{exp_str}</b>\n"
            f"• Ограничение на число вакансий в день снято.\n\n"
            f"Управлять фильтрами: /jobs"
        )
        await message.answer(confirm_msg, parse_mode=ParseMode.HTML)
        return

    # Record in SQLite + Postgres
    days = 30 if ("sub" in payload or "test" in payload) else None
    await record_payment(
        user_id=user_id,
        charge_id=charge_id,
        payment_type=payload,
        amount=amount,
        days_valid=days,
        currency=currency,
        status="completed",
    )

    # 1. Audit log strictly to ADMIN_LOG_CHAT_ID (or ADMIN_USER_ID DM), NEVER VIP/PUBLIC channels
    log_chat_id = settings.ADMIN_LOG_CHAT_ID or settings.ADMIN_USER_ID
    if (
        log_chat_id
        and str(log_chat_id) != str(settings.VIP_CHANNEL_ID)
        and str(log_chat_id) != str(settings.PUBLIC_CHANNEL_ID)
    ):
        log_text = (
            f"🧾 <b>Новая оплата Telegram Stars:</b>\n"
            f"• <b>User ID:</b> <code>{user_id}</code>\n"
            f"• <b>Payload:</b> <code>{html.escape(str(payload))}</code>\n"
            f"• <b>Сумма:</b> <code>{amount} {html.escape(str(payment.currency))}</code>\n"
            f"• <b>Charge ID:</b> <code>{html.escape(str(charge_id))}</code>\n"
            f"• <b>Время (UTC):</b> <code>{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}</code>"
        )
        try:
            await bot.send_message(
                chat_id=log_chat_id,
                text=log_text,
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.error(f"Failed to send payment audit log to {log_chat_id}: {e}")

    if lang == "ru":
        success_msg = f"{ICON_CHECK} <b>Оплата успешно получена ({amount} Stars)!</b>\n\n"
    else:
        success_msg = f"{ICON_CHECK} <b>Payment successfully received ({amount} Stars)!</b>\n\n"

    # 2. VIP Subscription: create single-use invite link
    if "sub" in payload or "test" in payload:
        try:
            invite = await bot.create_chat_invite_link(
                chat_id=settings.VIP_CHANNEL_ID,
                member_limit=1,
                expire_date=timedelta(days=2),
                name=f"VIP user {user_id}",
            )
            if lang == "ru":
                success_msg += (
                    f"{ICON_LINK} <b>Ваша одноразовая ссылка для входа в VIP-канал:</b>\n"
                    f"{invite.invite_link}\n\n"
                    f"<i>Ссылка действительна для 1 перехода. Сохраните её!</i>\n\n"
                )
            else:
                success_msg += (
                    f"{ICON_LINK} <b>Your one-time invite link to the VIP channel:</b>\n"
                    f"{invite.invite_link}\n\n"
                    f"<i>The link is valid for 1 join. Save it!</i>\n\n"
                )
        except Exception as e:
            logger.error(f"Failed to create VIP invite link: {e}")
            if lang == "ru":
                success_msg += (
                    "⚠️ Не удалось сгенерировать автоматическую ссылку. "
                    "Администратор уже уведомлен и добавит вас вручную: /paysupport\n\n"
                )
            else:
                success_msg += (
                    "⚠️ Failed to generate invite link automatically. "
                    "The administrator has been notified and will add you manually: /paysupport\n\n"
                )

    # 3. Dynamic in-memory leads CSV export
    try:
        csv_bytes = await get_or_build_leads_csv()
        if csv_bytes:
            csv_file = BufferedInputFile(csv_bytes, filename="leads_latest.csv")
            caption = f"{ICON_FILE} <b>Актуальный срез базы лидов в формате CSV</b>" if lang == "ru" else f"{ICON_FILE} <b>Latest leads database export (CSV)</b>"
            await bot.send_document(
                chat_id=user_id,
                document=csv_file,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
    except Exception as e:
        logger.error(f"Failed to generate or send CSV file: {e}")

    await message.answer(success_msg, parse_mode=ParseMode.HTML)


# ---------------- Background FL Radar Loop ----------------
def _resolve_channel_id(setting_val: Optional[str], env_name: str) -> Optional[str]:
    """Return configured Telegram channel ID or None if unset/placeholder."""
    raw = setting_val if setting_val is not None else os.getenv(env_name, "")
    cleaned = str(raw or "").strip()
    if cleaned in _PLACEHOLDER_CHANNEL_IDS:
        return None
    return cleaned


async def _send_delayed_public_teaser(
    target_bot: Bot,
    channel_id: str,
    lead: Dict[str, Any],
    delay_sec: float = PUBLIC_DELAY_SEC,
) -> bool:
    """Wait delay_sec and publish sanitized teaser to the public channel."""
    url_hash = str(lead.get("url_hash") or "")
    try:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        teaser_text = build_radar_public_teaser_text(lead)
        teaser_kb = build_radar_public_teaser_keyboard()
        sent_ok = await _send_message_with_retry(
            target_bot,
            label=f"fl_radar public teaser {url_hash[:8]} to {channel_id}",
            chat_id=channel_id,
            text=teaser_text,
            parse_mode=ParseMode.HTML,
            reply_markup=teaser_kb,
            disable_web_page_preview=True,
        )
        if sent_ok:
            logger.info(f"[fl_radar] Published delayed public teaser {url_hash[:8]} to {channel_id}.")
        return sent_ok
    except asyncio.CancelledError:
        logger.info(f"[fl_radar] Cancelled delayed public teaser {url_hash[:8]} on shutdown.")
        raise
    except Exception as e:
        logger.error(f"[fl_radar] Unexpected error in delayed public teaser {url_hash[:8]}: {e}")
        return False


def schedule_public_teaser(
    target_bot: Bot,
    channel_id: str,
    lead: Dict[str, Any],
    delay_sec: float = PUBLIC_DELAY_SEC,
    tasks_registry: Optional[Set[asyncio.Task]] = None,
) -> asyncio.Task:
    """Schedule non-blocking delayed public channel teaser and keep strong task reference."""
    registry = tasks_registry if tasks_registry is not None else _PUBLIC_DELAYED_TASKS
    task = asyncio.create_task(
        _send_delayed_public_teaser(
            target_bot=target_bot,
            channel_id=channel_id,
            lead=dict(lead),
            delay_sec=delay_sec,
        )
    )
    registry.add(task)
    task.add_done_callback(registry.discard)
    return task


async def enqueue_public_teaser_to_db(
    storage: Any,
    channel_id: str,
    lead: Dict[str, Any],
    delay_sec: float = PUBLIC_DELAY_SEC,
) -> None:
    """Persist a delayed public channel teaser in PostgreSQL."""
    url_hash = str(lead.get("url_hash") or "").strip()
    if not url_hash:
        return
    publish_at = datetime.now(timezone.utc) + timedelta(seconds=max(0.0, float(delay_sec)))
    payload = {
        "channel_id": str(channel_id),
        "url_hash": url_hash,
        "text": build_radar_public_teaser_text(lead),
    }
    await storage.enqueue_pending_teaser(
        url_hash=url_hash,
        payload_json=json.dumps(payload, ensure_ascii=False),
        publish_at=publish_at,
    )


async def process_pending_teasers(
    target_bot: Bot,
    storage: Optional[Any] = None,
    limit: int = 20,
    max_attempts: int = 3,
) -> int:
    """Fetch due persistent public teasers and publish them to Telegram."""
    v_storage = storage if storage is not None else get_vacancy_storage()
    if v_storage is None:
        return 0

    due_teasers = await v_storage.fetch_due_pending_teasers(
        now_utc=datetime.now(timezone.utc),
        limit=limit,
    )
    if not due_teasers:
        return 0

    sent_count = 0
    teaser_kb = build_radar_public_teaser_keyboard()
    fallback_channel_id = _resolve_channel_id(settings.PUBLIC_CHANNEL_ID, "PUBLIC_CHANNEL_ID")

    for teaser in due_teasers:
        try:
            payload = json.loads(teaser.payload_json or "{}")
        except Exception as exc:
            logger.warning(f"[fl_radar] Invalid payload_json for teaser {teaser.url_hash[:8]}: {exc}")
            await v_storage.mark_pending_teaser_failed(teaser.id, max_attempts=max_attempts)
            continue

        channel_id = str(payload.get("channel_id") or fallback_channel_id or "").strip()
        teaser_text = str(payload.get("text") or "").strip()
        if not channel_id or not teaser_text:
            await v_storage.mark_pending_teaser_failed(teaser.id, max_attempts=max_attempts)
            continue

        try:
            sent_ok = await _send_message_with_retry(
                target_bot,
                label=f"fl_radar persistent teaser {teaser.url_hash[:8]} to {channel_id}",
                chat_id=channel_id,
                text=teaser_text,
                parse_mode=ParseMode.HTML,
                reply_markup=teaser_kb,
                disable_web_page_preview=True,
            )
            if sent_ok:
                await v_storage.mark_pending_teaser_sent(teaser.id)
                sent_count += 1
                logger.info(
                    f"[fl_radar] Published persistent public teaser {teaser.url_hash[:8]} to {channel_id}."
                )
            else:
                attempts = await v_storage.mark_pending_teaser_failed(
                    teaser.id, max_attempts=max_attempts
                )
                logger.warning(
                    f"[fl_radar] Failed persistent public teaser {teaser.url_hash[:8]} "
                    f"(attempt {attempts}/{max_attempts})."
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempts = await v_storage.mark_pending_teaser_failed(
                teaser.id, max_attempts=max_attempts
            )
            logger.warning(
                f"[fl_radar] Error sending persistent teaser {teaser.url_hash[:8]} "
                f"(attempt {attempts}/{max_attempts}): {exc}"
            )
    return sent_count


async def fl_pending_teasers_loop(
    bot_instance: Optional[Bot] = None,
    poll_interval_sec: float = 30.0,
) -> None:
    """Background worker that dispatches due persistent public teasers every 30s."""
    target_bot = bot_instance or bot
    logger.info(f"[fl_radar] Persistent public teasers loop started (interval={poll_interval_sec}s).")
    while True:
        try:
            await process_pending_teasers(target_bot)
        except asyncio.CancelledError:
            logger.info("[fl_radar] Persistent public teasers loop stopped.")
            raise
        except Exception as exc:
            logger.warning(f"[fl_radar] Persistent public teasers loop error: {exc}")
        await asyncio.sleep(poll_interval_sec)


def _trim_seen_ids(seen_ids: Set[str], active_hashes: Set[str], max_size: int = MAX_SEEN_IDS) -> None:
    """Keep seen_ids bounded in memory without evicting currently active order hashes."""
    if len(seen_ids) <= max_size:
        return
    overflow = len(seen_ids) - max_size
    removable = [h for h in seen_ids if h not in active_hashes][:overflow]
    seen_ids.difference_update(removable)


_SEEN_FL_CONTENT_HASHES: Set[str] = set()


async def _sync_fl_seen_hashes_to_db(
    hashes_to_save: Set[str],
    sources_by_hash: Optional[Dict[str, str]] = None,
) -> None:
    """Persist freelance radar seen hashes to Supabase if vacancy storage is active."""
    v_storage = get_vacancy_storage()
    if v_storage is None or not hashes_to_save:
        return
    try:
        await v_storage.save_fl_seen_hashes(
            hashes_to_save,
            max_keep=MAX_SEEN_IDS,
            sources_by_hash=sources_by_hash,
        )
    except Exception as exc:
        logger.warning(f"[fl_radar] Failed to save fl_seen_hashes to DB: {exc}")


async def _load_recent_fl_content_hashes_from_db(hours: int = 72) -> Set[str]:
    v_storage = get_vacancy_storage()
    if v_storage is None:
        return set()
    try:
        return await v_storage.load_recent_fl_content_hashes(hours=hours, limit=MAX_SEEN_IDS)
    except Exception as exc:
        logger.warning(f"[fl_radar] Failed to load fl_seen_content_hashes from DB: {exc}")
        return set()


async def _sync_fl_content_hashes_to_db(
    content_hashes: Set[str],
    sources_by_content_hash: Optional[Dict[str, str]] = None,
) -> None:
    v_storage = get_vacancy_storage()
    if v_storage is None or not content_hashes:
        return
    try:
        await v_storage.save_fl_content_hashes(
            content_hashes,
            sources_by_hash=sources_by_content_hash,
        )
    except Exception as exc:
        logger.warning(f"[fl_radar] Failed to save fl_seen_content_hashes to DB: {exc}")


def _is_tg_freelance_source(source: str) -> bool:
    src = (source or "").strip().lower()
    return src == "tg_freelance" or "telegram" in src or src.startswith("tg_")


def _is_fail_closed_fl_source(source: str) -> bool:
    src = (source or "").strip().lower()
    return _is_tg_freelance_source(src) or src == "reddit" or src.startswith("reddit")


async def run_fl_radar_cycle(
    seen_ids: Set[str],
    silent: bool = False,
    bot_instance: Optional[Bot] = None,
    public_delay_sec: float = PUBLIC_DELAY_SEC,
    delayed_tasks: Optional[Set[asyncio.Task]] = None,
) -> int:
    """Run one Kwork + Telegram + Reddit radar pass.

    When silent=True (first pass after Render restart), loads current order hashes
    into seen_ids without sending alerts to channels or admin. Returns count of processed leads.
    """
    await init_db()
    _RADAR_STATS["cycles"] = _RADAR_STATS.get("cycles", 0) + 1
    _RADAR_STATS["last_run_at"] = datetime.now(timezone.utc)

    source_stats_out: Dict[str, Dict[str, Any]] = {
        "kwork": {},
        "tg": {},
        "reddit": {},
    }
    async with httpx.AsyncClient(follow_redirects=True, timeout=RADAR_HTTP_TIMEOUT) as client:
        results = await asyncio.gather(
            fetch_kwork(client, stats_out=source_stats_out["kwork"]),
            fetch_telegram_public_channels(client, stats_out=source_stats_out["tg"]),
            fetch_reddit_freelance(client, stats_out=source_stats_out["reddit"]),
            return_exceptions=True,
        )

    all_leads = []
    sources_stats = _RADAR_STATS.setdefault("sources", {})
    for source_key, res in zip(("kwork", "tg", "reddit"), results):
        if isinstance(res, list):
            st_info = source_stats_out[source_key]
            if "status" in st_info:
                sources_stats[source_key] = st_info
            else:
                sources_stats[source_key] = {
                    "raw": len(res),
                    "passed": len(res),
                    "count": len(res),
                    "status": "OK",
                }
            all_leads.extend(res)
        elif isinstance(res, Exception):
            err_msg = (
                f"HTTP {res.response.status_code}"
                if isinstance(res, httpx.HTTPStatusError)
                else (str(res)[:80] or type(res).__name__)
            )
            sources_stats[source_key] = {"raw": 0, "passed": 0, "count": 0, "status": err_msg}
            logger.warning(f"[fl_radar] Source {source_key} fetch failed: {res}")

    unique_leads = {}
    for lead in all_leads:
        url = (lead.get("url") or "").strip()
        if not url:
            continue
        url_hash = lead.get("url_hash") or compute_url_hash(url)
        lead["url_hash"] = url_hash
        unique_leads[url_hash] = lead

    deduped_leads = list(unique_leads.values())
    active_hashes = set(unique_leads.keys())
    sources_by_hash: Dict[str, str] = {}
    sources_by_content_hash: Dict[str, str] = {}
    for lead in deduped_leads:
        uh = str(lead.get("url_hash") or "")
        src = str(lead.get("source") or "unknown").strip().lower() or "unknown"
        if uh:
            sources_by_hash[uh] = src
        ch = lead.get("content_hash") or compute_fl_content_hash(
            str(lead.get("title") or ""),
            str(lead.get("raw_content") or ""),
        )
        lead["content_hash"] = ch
        if ch:
            sources_by_content_hash[ch] = src

    if deduped_leads:
        await save_leads_to_db(deduped_leads)

    db_content_hashes = await _load_recent_fl_content_hashes_from_db(hours=72)
    known_content_hashes: Set[str] = set(_SEEN_FL_CONTENT_HASHES) | db_content_hashes

    if silent:
        new_content_hashes: Set[str] = set()
        for lead in deduped_leads:
            seen_ids.add(lead["url_hash"])
            ch = str(lead.get("content_hash") or "")
            if ch:
                _SEEN_FL_CONTENT_HASHES.add(ch)
                new_content_hashes.add(ch)
        _trim_seen_ids(seen_ids, active_hashes)
        _RADAR_STATS["seen_count"] = len(seen_ids)
        if deduped_leads:
            save_sent_hashes(seen_ids)
            await _sync_fl_seen_hashes_to_db(active_hashes, sources_by_hash=sources_by_hash)
            await _sync_fl_content_hashes_to_db(
                new_content_hashes,
                sources_by_content_hash=sources_by_content_hash,
            )
        logger.info(
            f"[fl_radar] Silent warmup pass complete: indexed {len(deduped_leads)} orders "
            f"(seen_ids={len(seen_ids)})."
        )
        return 0

    new_leads = [lead for lead in deduped_leads if lead["url_hash"] not in seen_ids]
    skipped_seen_count = len(deduped_leads) - len(new_leads)
    if skipped_seen_count > 0:
        _RADAR_STATS["skipped_seen"] = _RADAR_STATS.get("skipped_seen", 0) + skipped_seen_count
    if not new_leads:
        _trim_seen_ids(seen_ids, active_hashes)
        _RADAR_STATS["seen_count"] = len(seen_ids)
        return 0

    vip_channel_id = _resolve_channel_id(settings.VIP_CHANNEL_ID, "VIP_CHANNEL_ID")
    public_channel_id = _resolve_channel_id(settings.PUBLIC_CHANNEL_ID, "PUBLIC_CHANNEL_ID")

    if not vip_channel_id:
        logger.warning("[fl_radar] VIP_CHANNEL_ID is not configured; skipping VIP channel posts.")
    if not public_channel_id:
        logger.warning("[fl_radar] PUBLIC_CHANNEL_ID is not configured; skipping public channel teasers.")

    if not vip_channel_id and not public_channel_id:
        for lead in new_leads:
            seen_ids.add(lead["url_hash"])
        _trim_seen_ids(seen_ids, active_hashes)
        _RADAR_STATS["seen_count"] = len(seen_ids)
        _RADAR_STATS["last_publish_error"] = "VIP_CHANNEL_ID and PUBLIC_CHANNEL_ID not configured"
        logger.warning("[fl_radar] Neither VIP_CHANNEL_ID nor PUBLIC_CHANNEL_ID is configured; skipping alerts.")
        return 0

    target_bot = bot_instance or bot
    sent_count = 0
    junk_count = 0
    dup_content_count = 0
    newly_seen_url_hashes: Set[str] = set()
    newly_seen_content_hashes: Set[str] = set()
    async with httpx.AsyncClient(follow_redirects=True, timeout=RADAR_HTTP_TIMEOUT) as ai_client:
        for lead in new_leads:
            url_hash = lead["url_hash"]
            content_hash = str(lead.get("content_hash") or "")
            lead_source = str(lead.get("source") or "unknown").strip().lower() or "unknown"

            # Content deduplication BEFORE Groq LLM call (blocks reposts across TG/Kwork/Reddit)
            if content_hash and content_hash in known_content_hashes:
                seen_ids.add(url_hash)
                newly_seen_url_hashes.add(url_hash)
                dup_content_count += 1
                _RADAR_STATS["skipped_seen"] = _RADAR_STATS.get("skipped_seen", 0) + 1
                logger.info(
                    f"[fl_radar] Filtered duplicate content {url_hash[:8]} ({lead_source}): "
                    f"{str(lead.get('title') or '')[:60]}"
                )
                continue

            ai_result = await analyze_freelance_lead(
                title=str(lead.get("title") or ""),
                body=str(lead.get("raw_content") or ""),
                source=lead_source,
                budget=str(lead.get("budget") or ""),
                client=ai_client,
            )
            if ai_result.is_junk:
                seen_ids.add(url_hash)
                newly_seen_url_hashes.add(url_hash)
                if content_hash:
                    known_content_hashes.add(content_hash)
                    _SEEN_FL_CONTENT_HASHES.add(content_hash)
                    newly_seen_content_hashes.add(content_hash)
                junk_count += 1
                logger.info(
                    f"[fl_radar] Filtered junk lead {url_hash[:8]} ({lead_source}): "
                    f"{str(lead.get('title') or '')[:60]}"
                )
                continue

            if _is_fail_closed_fl_source(lead_source) and not ai_result.used_llm:
                reason = ai_result.fallback_reason or ai_result.ai_verdict or "llm_fallback"
                if reason != "quota_exhausted":
                    seen_ids.add(url_hash)
                    newly_seen_url_hashes.add(url_hash)
                    if content_hash:
                        known_content_hashes.add(content_hash)
                        _SEEN_FL_CONTENT_HASHES.add(content_hash)
                        newly_seen_content_hashes.add(content_hash)
                    junk_count += 1
                logger.info(
                    f"[fl_radar] Skipped {lead_source} lead {url_hash[:8]} (fail-closed: {reason}): "
                    f"{str(lead.get('title') or '')[:60]}"
                )
                continue

            delivered = False

            # 1. VIP channel — instant post with direct order button
            if vip_channel_id:
                vip_text = build_radar_vip_text(lead, ai_result=ai_result)
                vip_kb = build_radar_vip_keyboard(lead.get("url", ""), use_ui_icons=True)
                vip_kwargs: Dict[str, Any] = dict(
                    chat_id=vip_channel_id,
                    text=vip_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                if vip_kb is not None:
                    vip_kwargs["reply_markup"] = vip_kb

                pub_errors: list[str] = []
                vip_ok = await _send_message_with_retry(
                    target_bot,
                    label=f"fl_radar VIP {url_hash[:8]} to {vip_channel_id}",
                    error_out=pub_errors,
                    **vip_kwargs,
                )
                if vip_ok:
                    delivered = True
                    _RADAR_STATS["vip_sent"] = _RADAR_STATS.get("vip_sent", 0) + 1
                    logger.info(f"[fl_radar] Published instant VIP lead {url_hash[:8]} to {vip_channel_id}.")
                elif pub_errors:
                    _RADAR_STATS["last_publish_error"] = pub_errors[-1]

            # 2. Public channel — delayed teaser without links/contacts
            if public_channel_id:
                v_storage = get_vacancy_storage()
                persisted_ok = False
                if v_storage is not None:
                    try:
                        await enqueue_public_teaser_to_db(
                            storage=v_storage,
                            channel_id=public_channel_id,
                            lead=lead,
                            delay_sec=public_delay_sec,
                        )
                        persisted_ok = True
                    except Exception as exc:
                        logger.warning(
                            f"[fl_radar] Failed to persist teaser {url_hash[:8]} to DB, "
                            f"falling back to RAM timer: {exc}"
                        )
                if not persisted_ok:
                    schedule_public_teaser(
                        target_bot=target_bot,
                        channel_id=public_channel_id,
                        lead=lead,
                        delay_sec=public_delay_sec,
                        tasks_registry=delayed_tasks,
                    )
                delivered = True

            if delivered:
                seen_ids.add(url_hash)
                newly_seen_url_hashes.add(url_hash)
                if content_hash:
                    known_content_hashes.add(content_hash)
                    _SEEN_FL_CONTENT_HASHES.add(content_hash)
                    newly_seen_content_hashes.add(content_hash)
                sent_count += 1
                await asyncio.sleep(1)

    _trim_seen_ids(seen_ids, active_hashes)
    if len(_SEEN_FL_CONTENT_HASHES) > MAX_SEEN_IDS:
        overflow = len(_SEEN_FL_CONTENT_HASHES) - MAX_SEEN_IDS
        for h in list(_SEEN_FL_CONTENT_HASHES)[:overflow]:
            _SEEN_FL_CONTENT_HASHES.discard(h)
    _RADAR_STATS["seen_count"] = len(seen_ids)
    if sent_count > 0 or junk_count > 0 or dup_content_count > 0:
        save_sent_hashes(seen_ids)
        await _sync_fl_seen_hashes_to_db(newly_seen_url_hashes, sources_by_hash=sources_by_hash)
        await _sync_fl_content_hashes_to_db(
            newly_seen_content_hashes,
            sources_by_content_hash=sources_by_content_hash,
        )
        if sent_count > 0 or dup_content_count > 0:
            logger.info(
                f"[fl_radar] Processed {sent_count} new radar lead(s) "
                f"(junk filtered: {junk_count}, content dups: {dup_content_count})."
            )
    return sent_count


async def fl_radar_loop(
    interval_seconds: Optional[int] = None,
    bot_instance: Optional[Bot] = None,
):
    """Background asyncio task polling Kwork & TG channels every 180s without crashing the bot."""
    interval = interval_seconds if interval_seconds is not None else settings.FL_RADAR_INTERVAL_SECONDS
    seen_ids: Set[str] = load_sent_hashes()
    v_storage = get_vacancy_storage()
    if v_storage is not None:
        try:
            db_hashes = await v_storage.load_fl_seen_hashes(limit=MAX_SEEN_IDS)
            if db_hashes:
                seen_ids.update(db_hashes)
                logger.info(f"[fl_radar] Loaded {len(db_hashes)} seen hashes from Supabase.")
        except Exception as exc:
            logger.warning(f"[fl_radar] Failed to load fl_seen_hashes from DB: {exc}")
    _trim_seen_ids(seen_ids, set())
    _RADAR_STATS["started_at"] = datetime.now(timezone.utc)
    _RADAR_STATS["seen_count"] = len(seen_ids)
    # Only run silent warmup on true cold start when seen_ids is empty;
    # if sent_hashes.json already exists, publish genuinely new leads immediately.
    first_pass = len(seen_ids) == 0
    consecutive_errors = 0
    target_bot = bot_instance or bot
    logger.info(f"[fl_radar] Background radar loop started (interval={interval}s, preloaded={len(seen_ids)}).")

    while True:
        sleep_for = interval
        try:
            await run_fl_radar_cycle(seen_ids=seen_ids, silent=first_pass, bot_instance=target_bot)
            first_pass = False
            consecutive_errors = 0
        except asyncio.CancelledError:
            logger.info("[fl_radar] Background radar loop stopped.")
            raise
        except (httpx.HTTPError, TimeoutError) as e:
            consecutive_errors += 1
            sleep_for = min(interval * (2 ** min(consecutive_errors, 3)), 1800)
            logger.warning(f"[fl_radar] Transient network error (streak={consecutive_errors}): {e}. Retry in {sleep_for}s.")
        except Exception as e:
            consecutive_errors += 1
            sleep_for = min(interval * (2 ** min(consecutive_errors, 3)), 1800)
            logger.exception(f"[fl_radar] Error in background radar cycle (streak={consecutive_errors}): {e}")

        try:
            await asyncio.sleep(sleep_for)
        except asyncio.CancelledError:
            logger.info("[fl_radar] Background radar loop stopped during sleep.")
            raise


# ---------------- FastAPI Webhook App ----------------
def _build_webhook_url(raw_url: str) -> str:
    """Normalize WEBHOOK_URL to end cleanly with /webhook without double slashes."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.endswith("/webhook"):
        return cleaned
    return f"{cleaned}/webhook"


@dp.error()
async def handle_dispatcher_error(event):
    """Ensure unhandled exceptions inside aiogram handlers are always logged with traceback."""
    logger.exception(
        "Unhandled exception in aiogram handler",
        exc_info=event.exception,
    )
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure DB tables exist
    await init_db()
    logger.info("Database initialized.")

    if settings.BOT_TOKEN != "dummy_token_for_tests":
        webhook_url = _build_webhook_url(settings.WEBHOOK_URL)
        if webhook_url:
            try:
                await bot.set_webhook(
                    url=webhook_url,
                    secret_token=settings.WEBHOOK_SECRET or None,
                )
                logger.info(
                    f"Telegram webhook set: url={webhook_url} "
                    f"(secret_token={'configured' if settings.WEBHOOK_SECRET else 'none'})"
                )
            except Exception:
                logger.exception(f"Failed to set Telegram webhook to {webhook_url}")
        else:
            logger.warning("WEBHOOK_URL is empty; skipping Telegram set_webhook.")
    else:
        logger.info("Skipping Telegram set_webhook in test mode.")

    vacancy_storage: Optional[PostgresVacancyStorage] = None
    vacancy_ingest_task: Optional[asyncio.Task] = None
    vacancy_dispatch_task: Optional[asyncio.Task] = None
    if (
        settings.VACANCY_MODULE_ENABLED
        and settings.DATABASE_URL
        and settings.BOT_TOKEN != "dummy_token_for_tests"
    ):
        try:
            vacancy_storage = PostgresVacancyStorage(settings.DATABASE_URL)
            await vacancy_storage.init()
            set_vacancy_storage(vacancy_storage)
            vac_model = (settings.LLM_MODEL or "").strip() or "openai/gpt-oss-120b"
            fl_model = (settings.FL_LLM_MODEL or "").strip() or "openai/gpt-oss-20b"
            synced_vac_quota = await LLM_DAILY_QUOTA.sync_from_storage(vacancy_storage, model=vac_model)
            synced_fl_quota = await FL_LLM_DAILY_QUOTA.sync_from_storage(vacancy_storage, model=fl_model)
            vacancy_ingest_task = asyncio.create_task(vacancy_ingest_loop(bot))
            vacancy_dispatch_task = asyncio.create_task(vacancy_dispatch_loop(bot))
            logger.info(
                f"[vacancies] PostgreSQL storage initialized "
                f"(vac_llm_usage={synced_vac_quota}, fl_llm_usage={synced_fl_quota}) "
                "and background tasks started."
            )
        except Exception:
            logger.exception("[vacancies] Failed to initialize PostgreSQL storage; module degraded.")
            vacancy_storage = None
            set_vacancy_storage(None)

    radar_task: Optional[asyncio.Task] = None
    pending_teasers_task: Optional[asyncio.Task] = None
    if settings.ENABLE_BACKGROUND_RADAR and settings.BOT_TOKEN != "dummy_token_for_tests":
        radar_task = asyncio.create_task(fl_radar_loop())
        if vacancy_storage is not None:
            pending_teasers_task = asyncio.create_task(fl_pending_teasers_loop(bot))
    else:
        logger.info("[fl_radar] Background radar loop disabled (test mode or ENABLE_BACKGROUND_RADAR=False).")

    yield

    # Shutdown
    for v_task in (vacancy_ingest_task, vacancy_dispatch_task, pending_teasers_task):
        if v_task is not None:
            v_task.cancel()
            with suppress(asyncio.CancelledError):
                await v_task

    if vacancy_storage is not None:
        try:
            await vacancy_storage.close()
        except Exception:
            logger.exception("[vacancies] Error closing PostgreSQL storage.")
        finally:
            set_vacancy_storage(None)

    if radar_task is not None:
        radar_task.cancel()
        try:
            await radar_task
        except asyncio.CancelledError:
            pass
    pending_public = list(_PUBLIC_DELAYED_TASKS)
    for task in pending_public:
        task.cancel()
    if pending_public:
        await asyncio.gather(*pending_public, return_exceptions=True)
    await bot.session.close()
    logger.info("Bot session closed.")


app = FastAPI(title="Lead Radar Telegram Stars Bot", lifespan=lifespan)


@app.get("/")
@app.get("/health")
async def health_check():
    """Healthcheck endpoint for monitoring / Render keep-alive."""
    return {"status": "ok", "service": "lead-radar", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(None),
):
    """Handle incoming Telegram webhook updates."""
    # Verify secret token with hmac.compare_digest; return 403 if empty or mismatch
    if (
        not settings.WEBHOOK_SECRET
        or not x_telegram_bot_api_secret_token
        or not hmac.compare_digest(x_telegram_bot_api_secret_token, settings.WEBHOOK_SECRET)
    ):
        logger.warning("Invalid or missing webhook secret token received.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid secret token",
        )

    try:
        data = await request.json()
        update = Update.model_validate(data, context={"bot": bot})
        await dp.feed_update(bot, update)
        return Response(status_code=status.HTTP_200_OK)
    except Exception:
        logger.exception("Error processing webhook update")
        return Response(status_code=status.HTTP_200_OK)
