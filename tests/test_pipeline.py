import hashlib
import os
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

from src.config import settings
from src.scraper import (
    clean_html,
    detect_stack,
    normalize_budget,
    compute_url_hash,
    get_or_build_leads_csv,
    is_vibecode_gig,
    _CSV_CACHE,
)
from src.seo_builder import generate_sitemap, generate_robots_txt, get_bot_username, sanitize_teaser_snippet
from src.publisher import build_teaser_text, build_teaser_keyboard, build_vibecode_pitch_text
from src.bot import (
    app,
    process_pre_checkout,
    process_successful_payment,
    process_buy_sub,
    process_buy_csv,
    handle_test_invoice,
)
from src.db import init_db, get_connection


# ---------------- Scraper Tests ----------------
def test_scraper_clean_html():
    raw = "<p>Senior <b>Python</b> Engineer with &amp; without experience.</p>"
    cleaned = clean_html(raw)
    assert cleaned == "Senior Python Engineer with & without experience."


def test_scraper_detect_stack():
    title = "Senior FastAPI & Django Backend Architect"
    text = "We build high-throughput microservices using PyTorch and PostgreSQL."
    tags = ["ai", "python"]
    detected = detect_stack(title, text, tags)
    assert "python" in detected
    assert "backend" in detected
    assert "ai" in detected


def test_scraper_normalize_budget():
    assert normalize_budget("$120,000 / year", ["python"]) == "$120,000 / year"
    default_rust = normalize_budget(None, ["rust"])
    assert "$130,000" in default_rust


def test_scraper_url_hash_deduplication():
    url1 = "https://example.com/job/1"
    url2 = "https://example.com/job/1"
    url3 = "https://example.com/job/2"

    hash1 = compute_url_hash(url1)
    hash2 = compute_url_hash(url2)
    hash3 = compute_url_hash(url3)

    assert hash1 == hash2
    assert hash1 != hash3
    assert hash1 == hashlib.sha256(url1.strip().encode("utf-8")).hexdigest()


def test_scraper_is_vibecode_gig():
    assert is_vibecode_gig("Need a Telegram bot developer for crypto project")
    assert is_vibecode_gig("Python script for web scraping and data extraction")
    assert is_vibecode_gig("FastAPI MVP landing backend for AI startup")
    assert is_vibecode_gig("Autonomous AI Agent workflow with LangGraph")
    assert is_vibecode_gig("Webhook integration and automation pipeline")
    # Negative cases
    assert not is_vibecode_gig("Manual Financial Auditor", "Corporate accounting in SAP")
    assert not is_vibecode_gig("Senior Java Architect", "Enterprise banking monolith maintenance")


# ---------------- SEO Builder Tests ----------------
def test_seo_robots_txt():
    robots = generate_robots_txt("https://steelsv.github.io/money/sitemap.xml")
    assert "User-agent: *" in robots
    assert "Allow: /" in robots
    assert "Sitemap: https://steelsv.github.io/money/sitemap.xml" in robots


def test_publisher_vibecode_pitch_text():
    lead = {
        "title": "Need a Telegram Bot for Automated Lead Gen",
        "source": "reddit_forhire",
        "url": "https://reddit.com/r/forhire/comments/example",
        "budget": "$1,500 - $3,000",
    }
    pitch = build_vibecode_pitch_text(lead)
    assert "@EarnWithAlfaBot" in pitch
    assert "https://steelsv.github.io/money/" in pitch
    assert "working prototype within 24-48 hours" in pitch
    assert "Need a Telegram Bot for Automated Lead Gen" in pitch
    assert "https://reddit.com/r/forhire/comments/example" in pitch
def test_seo_sitemap_generation():
    pages = ["index.html", "python-remote-contracts.html", "rust-b2b-gigs.html"]
    base_url = "https://lead-radar.github.io"
    sitemap_xml = generate_sitemap(pages, base_url)

    assert '<?xml version="1.0" encoding="UTF-8"?>' in sitemap_xml
    assert '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' in sitemap_xml
    assert "<loc>https://lead-radar.github.io/index.html</loc>" in sitemap_xml
    assert "<loc>https://lead-radar.github.io/python-remote-contracts.html</loc>" in sitemap_xml
    assert "<priority>1.0</priority>" in sitemap_xml
    assert "</urlset>" in sitemap_xml


def test_seo_bot_username():
    username = get_bot_username()
    assert username == settings.BOT_USERNAME.lstrip("@")
    assert username == "EarnWithAlfaBot"


# ---------------- Publisher Tests ----------------
def test_publisher_teaser_text():
    lead = {
        "title": "Senior Rust Engineer",
        "stack": "rust, backend",
        "budget": "$150,000 - $200,000",
    }
    teaser = build_teaser_text(lead)
    assert "Senior Rust Engineer" in teaser
    assert "#rust" in teaser
    assert "$150,000 - $200,000" in teaser
    assert "Прямые контакты заказчика" in teaser


def test_publisher_teaser_keyboard():
    lead_id = 42
    keyboard = build_teaser_keyboard(lead_id)
    button = keyboard.inline_keyboard[0][0]

    expected_url = f"https://t.me/EarnWithAlfaBot?start=lead_{lead_id}"
    assert button.url == expected_url
    assert "Получить контакт лида" in button.text


# ---------------- Bot & FastAPI Tests ----------------
@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_bot_health_endpoint(client):
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"
    assert "timestamp" in data


def test_bot_webhook_secret_verification(client):
    # Missing or wrong secret should return 403
    response_no_secret = client.post("/webhook", json={"update_id": 100})
    assert response_no_secret.status_code == 403

    response_wrong_secret = client.post(
        "/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "invalid_secret"},
        json={"update_id": 100},
    )
    assert response_wrong_secret.status_code == 403

    # Correct secret token should pass
    response_valid = client.post(
        "/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": settings.WEBHOOK_SECRET},
        json={"update_id": 100},
    )
    assert response_valid.status_code == 200


def test_bot_pre_checkout_query():
    async def _test():
        mock_query = AsyncMock()
        mock_query.from_user.id = 999
        mock_query.invoice_payload = "sub_vip_30d"
        mock_query.currency = "XTR"
        mock_query.total_amount = 250

        await process_pre_checkout(mock_query)
        mock_query.answer.assert_called_once_with(ok=True)

    import asyncio
    asyncio.run(_test())


def test_bot_successful_payment():
    async def _test():
        await init_db()

        mock_payment = MagicMock()
        mock_payment.telegram_payment_charge_id = "test_charge_stars_777"
        mock_payment.invoice_payload = "sub_vip_30d"
        mock_payment.total_amount = 250
        mock_payment.currency = "XTR"

        mock_message = AsyncMock()
        mock_message.successful_payment = mock_payment
        mock_message.from_user.id = 123456789

        invite_mock = MagicMock()
        invite_mock.invite_link = "https://t.me/+vip_invite_mock"

        send_msg_mock = AsyncMock()
        send_doc_mock = AsyncMock()

        with patch("src.bot.bot.create_chat_invite_link", new=AsyncMock(return_value=invite_mock)), \
             patch("src.bot.bot.send_message", new=send_msg_mock), \
             patch("src.bot.bot.send_document", new=send_doc_mock):
            await process_successful_payment(mock_message)

        # Verify service audit log post sent to channel
        send_msg_mock.assert_called_once()
        log_call_args = send_msg_mock.call_args.kwargs
        assert log_call_args["chat_id"] in [settings.ADMIN_LOG_CHAT_ID, settings.VIP_CHANNEL_ID]
        assert "123456789" in log_call_args["text"]
        assert "test_charge_stars_777" in log_call_args["text"]
        assert "sub_vip_30d" in log_call_args["text"]
        assert "250 XTR" in log_call_args["text"]

        # Verify CSV document sent
        send_doc_mock.assert_called_once()
        doc_call_args = send_doc_mock.call_args.kwargs
        assert doc_call_args["chat_id"] == 123456789
        assert doc_call_args["document"].filename == "leads_latest.csv"

        # Verify message sent to user contains invite link
        mock_message.answer.assert_called_once()
        reply_text = mock_message.answer.call_args[0][0]
        assert "Оплата успешно получена (250 Stars)" in reply_text
        assert "https://t.me/+vip_invite_mock" in reply_text

        # Verify payment recorded in SQLite
        conn = await get_connection()
        try:
            async with conn.execute(
                "SELECT user_id, charge_id, amount, payment_type FROM payments WHERE charge_id = ?",
                ("test_charge_stars_777",),
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row[0] == 123456789
                assert row[1] == "test_charge_stars_777"
                assert row[2] == 250
                assert row[3] == "sub_vip_30d"
        finally:
            await conn.close()

    import asyncio
    asyncio.run(_test())


def test_bot_test_invoice_command():
    async def _test():
        # Case 1: Unauthorized user
        msg_unauth = AsyncMock()
        msg_unauth.from_user.id = 11111
        settings.ADMIN_USER_ID = 99999

        await handle_test_invoice(msg_unauth)
        msg_unauth.answer.assert_called_once_with("⛔ Команда доступна только администратору.")
        assert not msg_unauth.answer_invoice.called

        # Case 2: Authorized admin user
        msg_auth = AsyncMock()
        msg_auth.from_user.id = 99999
        await handle_test_invoice(msg_auth)

        msg_auth.answer_invoice.assert_called_once()
        inv_kwargs = msg_auth.answer_invoice.call_args.kwargs
        assert inv_kwargs["currency"] == "XTR"
        assert inv_kwargs["provider_token"] == ""
        assert inv_kwargs["prices"][0].amount == 1
        assert "1 Star" in inv_kwargs["title"]

    import asyncio
    asyncio.run(_test())


def test_scraper_get_or_build_leads_csv_cache():
    async def _test():
        # Clear cache first
        _CSV_CACHE["data"] = None
        _CSV_CACHE["timestamp"] = None

        csv_bytes_1 = await get_or_build_leads_csv(force_refresh=True)
        assert isinstance(csv_bytes_1, bytes)
        csv_text_1 = csv_bytes_1.decode("utf-8")
        assert "id,title,company,url,stack,budget,source,created_at" in csv_text_1

        # Check cache populated
        assert _CSV_CACHE["data"] is not None
        assert _CSV_CACHE["timestamp"] is not None

        # Second call should return cached bytes
        csv_bytes_2 = await get_or_build_leads_csv(force_refresh=False)
        assert csv_bytes_2 is csv_bytes_1

    import asyncio
    asyncio.run(_test())


def test_seo_teaser_sanitizer():
    raw = "Contact bob@startup.io or visit https://startup.io/careers/senior-dev to apply now!"
    sanitized = sanitize_teaser_snippet(raw)
    assert "bob@startup.io" not in sanitized
    assert "[контакт скрыт]" in sanitized
    assert "https://startup.io" not in sanitized
    assert "[ссылка скрыта]" in sanitized


def test_bot_invoices_xtr_currency():
    async def _test():
        mock_callback = AsyncMock()
        mock_callback.message.answer_invoice = AsyncMock()

        # Test VIP Sub Invoice
        await process_buy_sub(mock_callback)
        sub_kwargs = mock_callback.message.answer_invoice.call_args.kwargs
        assert sub_kwargs["currency"] == "XTR"
        assert sub_kwargs["provider_token"] == ""
        assert sub_kwargs["prices"][0].amount == settings.STARS_PRICE_SUB

        # Test CSV Invoice
        await process_buy_csv(mock_callback)
        csv_kwargs = mock_callback.message.answer_invoice.call_args.kwargs
        assert csv_kwargs["currency"] == "XTR"
        assert csv_kwargs["provider_token"] == ""
        assert csv_kwargs["prices"][0].amount == settings.STARS_PRICE_CSV

    import asyncio
    asyncio.run(_test())
