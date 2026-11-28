import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import (
    Message,
    PreCheckoutQuery,
    LabeledPrice,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    FSInputFile,
    BufferedInputFile,
    Update,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from fastapi import FastAPI, Header, HTTPException, Request, Response, status

from src.config import settings
from src.db import get_connection, init_db
from src.scraper import get_or_build_leads_csv

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "leads_latest.csv"

# Aiogram setup
bot = Bot(token=settings.BOT_TOKEN)
dp = Dispatcher()


# ---------------- Keyboards ----------------
def get_main_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=f"⭐ Подписка VIP ({settings.STARS_PRICE_SUB} Stars)",
            callback_data="buy_sub",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=f"📁 Полная база CSV ({settings.STARS_PRICE_CSV} Stars)",
            callback_data="buy_csv",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="📢 Публичный радар",
            url=f"https://t.me/{settings.PUBLIC_CHANNEL_ID.lstrip('@')}",
        )
    )
    return builder.as_markup()


# ---------------- DB Helpers ----------------
async def record_payment(
    user_id: int, charge_id: str, payment_type: str, amount: int, days_valid: Optional[int] = None
):
    """Save successful payment into SQLite."""
    expires_at = None
    if days_valid:
        expires_at = datetime.now(timezone.utc) + timedelta(days=days_valid)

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


async def get_lead_by_id(lead_id: int):
    """Fetch lead details by id."""
    conn = await get_connection()
    try:
        async with conn.execute(
            "SELECT id, title, company, url, stack, budget, source, raw_content FROM leads WHERE id = ?",
            (lead_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None
    finally:
        await conn.close()


# ---------------- Handlers ----------------
@dp.message(CommandStart())
async def handle_start(message: Message, command: CommandObject):
    """Handle /start with optional deep-link payload (e.g. lead_12)."""
    args = command.args
    user_name = message.from_user.first_name if message.from_user else "друг"

    if args and args.startswith("lead_"):
        try:
            lead_id = int(args.replace("lead_", ""))
            lead = await get_lead_by_id(lead_id)
            if lead:
                title = lead.get("title", "")
                budget = lead.get("budget", "По договоренности")
                stack = lead.get("stack", "")
                url = lead.get("url", "")
                company = lead.get("company", "Прямой работодатель")
                desc = (lead.get("raw_content") or "")[:300]

                text = (
                    f"🎁 <b>Бесплатный демо-доступ к лиду #{lead_id}:</b>\n\n"
                    f"📌 <b>{title}</b>\n"
                    f"🏢 <b>Компания:</b> {company}\n"
                    f"🛠 <b>Стек:</b> {stack}\n"
                    f"💰 <b>Бюджет:</b> {budget}\n\n"
                    f"📝 <b>Описание:</b> {desc}...\n\n"
                    f"🔗 <b>Прямой контакт:</b> {url}\n\n"
                    f"💡 <i>В закрытом VIP-канале ежедневно публикуются десятки таких заказов с проверенными прямыми контактами!</i>"
                )
                await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=get_main_menu_keyboard())
                return
        except Exception as e:
            logger.warning(f"Error handling deep link {args}: {e}")

    welcome_text = (
        f"👋 Привет, {user_name}!\n\n"
        f"Это <b>Lead Radar</b> — радар высокооплачиваемых удаленных B2B-контрактов, грантов и IT-заказов.\n\n"
        f"Мы парсим и фильтруем вакансии и прямые лиды из закрытых источников, Hacker News, Remotive и агрегаторов.\n\n"
        f"<b>Что доступно:</b>\n"
        f"⭐ <b>VIP-канал (30 дней)</b> — моментальные уведомления о новых заказах с прямыми контактами ({settings.STARS_PRICE_SUB} Stars).\n"
        f"📁 <b>Полная база CSV</b> — выгрузка актуальных лидов за последние 30 дней ({settings.STARS_PRICE_CSV} Stars).\n\n"
        f"Выберите действие ниже:"
    )
    await message.answer(welcome_text, parse_mode=ParseMode.HTML, reply_markup=get_main_menu_keyboard())


@dp.message(Command("terms"))
async def handle_terms(message: Message):
    """Handle /terms command (Terms of Service for Telegram Stars compliance)."""
    terms_text = (
        "📄 <b>Условия предоставления услуг (Terms of Service)</b>\n\n"
        "1. <b>Предмет:</b> Сервис Lead Radar предоставляет информационный доступ к базе удаленных вакансий, B2B-контрактов и заказов.\n"
        "2. <b>Оплата:</b> Оплата производится цифровой валютой Telegram Stars (XTR).\n"
        "3. <b>Доступ:</b> После подтверждения оплаты цифровой доступ в приватный VIP-канал и/или файл базы данных CSV предоставляется автоматически и моментально.\n"
        "4. <b>Возвраты:</b> В силу цифровой природы продукта возврат осуществляется в соответствии с правилами платформы Telegram.\n"
        "5. <b>Поддержка:</b> По всем вопросам обращайтесь через команду /paysupport."
    )
    await message.answer(terms_text, parse_mode=ParseMode.HTML)


@dp.message(Command("paysupport"))
async def handle_paysupport(message: Message):
    """Handle /paysupport command (Customer support for payments)."""
    support_text = (
        "🛠 <b>Поддержка по оплатам (Payment Support)</b>\n\n"
        "Если у вас возникли вопросы по списанию Telegram Stars или выдаче доступа:\n"
        "• Напишите администратору: @dopetrovichmoney\n"
        "• Укажите ID вашего платежа (charge_id) и ваш Telegram ID.\n"
        "Мы оперативно поможем решить любую проблему!"
    )
    await message.answer(support_text, parse_mode=ParseMode.HTML)


# ---------------- Callbacks & Invoices ----------------
@dp.message(Command("test_invoice"))
async def handle_test_invoice(message: Message):
    """Admin command to test full Stars payment cycle (1 Star)."""
    user_id = message.from_user.id if message.from_user else 0
    if not settings.ADMIN_USER_ID or user_id != settings.ADMIN_USER_ID:
        await message.answer("⛔ Команда доступна только администратору.")
        return

    await message.answer_invoice(
        title="Тестовый заказ Lead Radar (1 Star)",
        description="Тестирование полного цикла оплаты: запись в БД, сервисный лог, VIP инвайт-ссылка и выгрузка CSV базы.",
        payload="test_full_access_1star",
        currency="XTR",
        prices=[LabeledPrice(label="Тестовый доступ", amount=1)],
        provider_token="",  # Required empty for Telegram Stars
    )


@dp.callback_query(F.data == "buy_sub")
async def process_buy_sub(callback):
    """Send invoice for VIP subscription via Telegram Stars."""
    await callback.message.answer_invoice(
        title="VIP Подписка Lead Radar (30 дней)",
        description="Доступ в закрытый VIP-канал с полными контактами заказчиков и мгновенными уведомлениями.",
        payload="sub_vip_30d",
        currency="XTR",
        prices=[LabeledPrice(label="Подписка на 30 дней", amount=settings.STARS_PRICE_SUB)],
        provider_token="",  # Required empty for Telegram Stars
    )
    await callback.answer()


@dp.callback_query(F.data == "buy_csv")
async def process_buy_csv(callback):
    """Send invoice for latest CSV database export."""
    await callback.message.answer_invoice(
        title="Выгрузка полной базы лидов (CSV)",
        description="Свежий срез сотен верифицированных контрактов и прямых контактов в формате CSV.",
        payload="export_csv_leads",
        currency="XTR",
        prices=[LabeledPrice(label="База лидов CSV", amount=settings.STARS_PRICE_CSV)],
        provider_token="",  # Required empty for Telegram Stars
    )
    await callback.answer()


# ---------------- Telegram Stars PreCheckout & Success ----------------
@dp.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    """Approve checkout within 10-second limit."""
    logger.info(f"PreCheckoutQuery received from user {pre_checkout_query.from_user.id}, payload: {pre_checkout_query.invoice_payload}")
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: Message):
    """Process payment, grant VIP invite link, send leads CSV, and emit audit log."""
    payment = message.successful_payment
    charge_id = payment.telegram_payment_charge_id
    payload = payment.invoice_payload
    amount = payment.total_amount
    user_id = message.from_user.id

    logger.info(f"Successful payment! User: {user_id}, Charge: {charge_id}, Amount: {amount} {payment.currency}, Payload: {payload}")

    # Record in SQLite
    days = 30 if ("sub" in payload or "test" in payload) else None
    await record_payment(
        user_id=user_id,
        charge_id=charge_id,
        payment_type=payload,
        amount=amount,
        days_valid=days,
    )

    # 1. Audit log post to VIP_CHANNEL_ID / ADMIN_LOG_CHAT_ID
    log_chat_id = settings.ADMIN_LOG_CHAT_ID or settings.VIP_CHANNEL_ID
    log_text = (
        f"🧾 <b>Новая оплата Telegram Stars:</b>\n"
        f"• <b>User ID:</b> <code>{user_id}</code>\n"
        f"• <b>Payload:</b> <code>{payload}</code>\n"
        f"• <b>Сумма:</b> <code>{amount} {payment.currency}</code>\n"
        f"• <b>Charge ID:</b> <code>{charge_id}</code>\n"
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

    success_msg = f"🎉 <b>Оплата успешно получена ({amount} Stars)!</b>\n\n"

    # 2. VIP Subscription: create single-use invite link
    if "sub" in payload or "test" in payload:
        try:
            invite = await bot.create_chat_invite_link(
                chat_id=settings.VIP_CHANNEL_ID,
                member_limit=1,
                expire_date=timedelta(days=2),
                name=f"VIP user {user_id}",
            )
            success_msg += (
                f"🔗 <b>Ваша одноразовая ссылка для входа в VIP-канал:</b>\n"
                f"{invite.invite_link}\n\n"
                f"<i>Ссылка действительна для 1 перехода. Сохраните её!</i>\n\n"
            )
        except Exception as e:
            logger.error(f"Failed to create VIP invite link: {e}")
            success_msg += (
                "⚠️ Не удалось сгенерировать автоматическую ссылку. "
                "Администратор уже уведомлен и добавит вас вручную: /paysupport\n\n"
            )

    # 3. Dynamic in-memory leads CSV export
    try:
        csv_bytes = await get_or_build_leads_csv()
        if csv_bytes:
            csv_file = BufferedInputFile(csv_bytes, filename="leads_latest.csv")
            await bot.send_document(
                chat_id=user_id,
                document=csv_file,
                caption="📊 <b>Актуальный срез базы лидов в формате CSV</b>",
                parse_mode=ParseMode.HTML,
            )
    except Exception as e:
        logger.error(f"Failed to generate or send CSV file: {e}")

    await message.answer(success_msg, parse_mode=ParseMode.HTML)


# ---------------- FastAPI Webhook App ----------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure DB tables exist
    await init_db()
    logger.info("Database initialized.")
    yield
    # Shutdown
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
    # Verify secret token if configured
    if settings.WEBHOOK_SECRET:
        if x_telegram_bot_api_secret_token != settings.WEBHOOK_SECRET:
            logger.warning("Invalid webhook secret token received.")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid secret token",
            )

    try:
        data = await request.json()
        update = Update.model_validate(data, context={"bot": bot})
        await dp.feed_update(bot, update)
        return Response(status_code=status.HTTP_200_OK)
    except Exception as e:
        logger.error(f"Error processing webhook update: {e}")
        return Response(status_code=status.HTTP_200_OK)
