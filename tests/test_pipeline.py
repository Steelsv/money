import hashlib
import os
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

from src.config import settings
from src.scraper import clean_html, detect_stack, normalize_budget, compute_url_hash
from src.seo_builder import generate_sitemap, get_bot_username
from src.publisher import build_teaser_text, build_teaser_keyboard
from src.bot import (
    app,
    process_pre_checkout,
    process_successful_payment,
    process_buy_sub,
    process_buy_csv,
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


# ---------------- SEO Builder Tests ----------------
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

        with patch("src.bot.bot.create_chat_invite_link", new=AsyncMock(return_value=invite_mock)), \
             patch("src.bot.bot.send_document", new=AsyncMock()):
            await process_successful_payment(mock_message)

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
