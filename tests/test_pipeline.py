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
    extract_bounty_amount,
    extract_ru_budget,
    fetch_kwork,
    has_radar_stop_words,
    RADAR_STOP_WORDS,
    save_leads_to_db,
    _CSV_CACHE,
)
from src.seo_builder import (
    generate_sitemap,
    generate_robots_txt,
    get_bot_username,
    sanitize_teaser_snippet,
    fetch_all_leads as seo_fetch_all_leads,
)
from src.publisher import (
    build_teaser_text,
    build_teaser_keyboard,
    build_vibecode_pitch_text,
    build_admin_alert_keyboard,
    build_vip_text,
    build_vip_keyboard,
    publish_leads,
    fetch_unposted_leads,
    load_sent_hashes,
    save_sent_hashes,
)
from src.bot import (
    app,
    process_pre_checkout,
    process_successful_payment,
    process_buy_sub,
    process_buy_csv,
    handle_test_invoice,
    handle_start,
    handle_terms,
    handle_paysupport,
    get_main_menu_keyboard,
    get_user_lang,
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
    assert normalize_budget(None, ["rust"]) == "По договорённости"
    assert normalize_budget("", ["python"]) == "По договорённости"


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
    from src.scraper import DEFAULT_BUDGETS
    # Corporate full-time exclusions (title or real budget)
    assert not is_vibecode_gig("Senior Telegram bot developer")
    assert not is_vibecode_gig("Staff Automation Engineer")
    assert not is_vibecode_gig("Principal Scraper Architect")
    assert not is_vibecode_gig("Engineering Manager for Telegram bot")
    assert not is_vibecode_gig("Director of Web Scraping")
    assert not is_vibecode_gig("Head of Automation Systems")
    assert not is_vibecode_gig("Telegram bot developer (Full-time)")
    assert not is_vibecode_gig("Telegram bot developer", budget="$120,000 / yr")
    assert not is_vibecode_gig("Telegram bot developer", budget="Annual Salary $90k")
    assert not is_vibecode_gig("[Hiring] Senior Automation Engineer", source="reddit_forhire")

    # Default unspecified budgets must NOT trigger corporate exclusion
    assert is_vibecode_gig("Need a Telegram bot developer for crypto project", budget="По договорённости")
    assert is_vibecode_gig("Python script for web scraping and data extraction", budget="Договорная")
    assert is_vibecode_gig("Real estate scraper tool", budget="Negotiable ($)")

    # GitHub Bounty source
    assert is_vibecode_gig("[radar] SN open bounty", source="github_bounty")
    assert is_vibecode_gig("Add explorerUrl: GIWA link ($100 bounty)", source="github_bounty")
    assert not is_vibecode_gig("Senior Cloud Infrastructure Architect", source="github_bounty")

    # HN Freelance source
    assert is_vibecode_gig("HN Freelance Request", text="Need a Python developer for Telegram bot and web scraper", source="hn_freelance")
    assert is_vibecode_gig("HN Freelance: MVP", text="Looking for freelance contractor to build FastAPI MVP", source="hn_freelance")
    assert not is_vibecode_gig("HN Freelance Request", text="We need senior staff manager full-time", source="hn_freelance")
    assert not is_vibecode_gig("HN Freelance Request", text="Seeking manual tax accounting help", source="hn_freelance")

    # Reddit [Hiring] backwards compatibility
    assert is_vibecode_gig("[Hiring] Need a quick web tool", source="reddit_forhire")
    assert is_vibecode_gig("[Hiring] Simple database fix", text="r/freelance_forhire")
    assert is_vibecode_gig("[Hiring] Build prototype", source="reddit_freelance_forhire")

    # Project keywords strictly in title
    assert is_vibecode_gig("Need a Telegram bot developer for crypto project")
    assert is_vibecode_gig("Python script for web scraping and data extraction")
    assert is_vibecode_gig("FastAPI MVP landing backend for AI startup")
    assert is_vibecode_gig("Autonomous AI Agent workflow with LangGraph")
    assert is_vibecode_gig("Webhook integration and automation pipeline")
    assert is_vibecode_gig("Discord bot builder for community")
    assert is_vibecode_gig("Real estate scraper tool")
    assert is_vibecode_gig("Web scraping task with Playwright")
    assert is_vibecode_gig("Landing page redesign in Tailwind")
    assert is_vibecode_gig("Freelance Python dev for 1 week")
    assert is_vibecode_gig("Quick gig: connect Stripe webhook")
    assert is_vibecode_gig("Short contract for backend API")

    # Negative: keywords only in company or text, not in title (for generic sources)
    assert not is_vibecode_gig("Software Engineer", text="We build telegram bots and web scraping tools")
    assert not is_vibecode_gig("Backend Developer", text="Looking for freelance gig contract work")

    # Negative: non-project corporate jobs
    assert not is_vibecode_gig("Manual Financial Auditor", "Corporate accounting in SAP")
    assert not is_vibecode_gig("Java Architect", "Enterprise banking monolith maintenance")


# ---------------- SEO Builder Tests ----------------
def test_seo_google_verification_file():
    from src.seo_builder import DOCS_DIR
    gsc_path = DOCS_DIR / "googlec0e29da8386b3d6f.html"
    assert gsc_path.exists()
    content = gsc_path.read_text(encoding="utf-8").strip()
    assert content == "google-site-verification: googlec0e29da8386b3d6f.html"


def test_seo_robots_txt():
    robots = generate_robots_txt("https://steelsv.github.io/money/sitemap.xml")
    assert "User-agent: *" in robots
    assert "Allow: /" in robots
    assert "Sitemap: https://steelsv.github.io/money/sitemap.xml" in robots


def test_publisher_vibecode_pitch_text():
    from src.icons import ICON_TARGET, ICON_MONEY, ICON_RADAR, ICON_DOC

    lead = {
        "title": "Need a Telegram Bot for Automated Lead Gen",
        "source": "reddit_forhire",
        "url": "https://reddit.com/r/forhire/comments/example",
        "budget": "$1,500 - $3,000",
        "raw_content": "<p>Build a <b>Python</b> bot &amp; scraper.</p>",
    }
    alert = build_vibecode_pitch_text(lead)
    assert f"{ICON_TARGET} <b>Need a Telegram Bot for Automated Lead Gen</b>" in alert
    assert f"{ICON_MONEY} $1,500 - $3,000  ·  {ICON_RADAR} reddit_forhire" in alert
    assert f"{ICON_DOC} Build a Python bot &amp; scraper." in alert
    assert "Шаблон" not in alert
    assert "working prototype" not in alert
    assert "https://reddit.com/r/forhire/comments/example" not in alert

    kb = build_admin_alert_keyboard(lead["url"])
    assert kb is not None
    btn = kb.inline_keyboard[0][0]
    assert btn.text == "Открыть заказ ↗"
    assert btn.url == "https://reddit.com/r/forhire/comments/example"
    assert "<tg-emoji" not in btn.text


def test_publisher_vip_clean_html_and_keyboard():
    from src.icons import ICON_VIP, ICON_DOC

    lead = {
        "title": "Senior Python Engineer",
        "company": "Acme Corp",
        "url": "https://example.com/jobs/python-senior",
        "stack": "python, backend",
        "budget": "$120,000 / yr",
        "source": "remotive",
        "raw_content": '<div class="content-intro"><p>Join our <strong>core</strong> team &amp; build APIs.</p></div>',
    }
    vip_text = build_vip_text(lead)
    assert ICON_VIP in vip_text
    assert ICON_DOC in vip_text
    assert "<div" not in vip_text
    assert "<p>" not in vip_text
    assert "Join our core team &amp; build APIs." in vip_text
    assert "https://example.com/jobs/python-senior" not in vip_text

    kb = build_vip_keyboard(lead["url"])
    assert kb is not None
    btn = kb.inline_keyboard[0][0]
    assert btn.text == "Прямая ссылка / Отклик ↗"
    assert btn.url == "https://example.com/jobs/python-senior"
    assert "<tg-emoji" not in btn.text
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
    assert "Открыть контакт в боте" in button.text
    assert "<tg-emoji" not in button.text


def test_publisher_deduplication_via_sent_hashes(tmp_path, monkeypatch):
    """Verify that publisher never resends leads whose url_hash is in sent_hashes.json even on fresh DB."""
    import asyncio
    import json
    from unittest.mock import AsyncMock, patch
    from src.db import init_db, get_connection

    test_sent_file = tmp_path / "sent_hashes.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            # Insert 1 vibecode lead and 1 normal lead
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 0)
                """,
                ("Vibecode Gig 1", "Startup A", "https://example.com/vibe1", "hash_vibe_1", "python", "$100", "hn_freelance", "content1")
            )
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
                """,
                ("Normal Lead 1", "Company B", "https://example.com/norm1", "hash_norm_1", "backend", "$120,000", "remotive", "content2")
            )
            await conn.commit()
        finally:
            await conn.close()

        mock_send_msg = AsyncMock()
        mock_bot_instance = AsyncMock()
        mock_bot_instance.send_message = mock_send_msg
        mock_bot_instance.session.close = AsyncMock()

        # Run 1: First run on fresh database -> sends both
        with patch("src.publisher.Bot", return_value=mock_bot_instance), \
             patch("src.publisher.settings.ADMIN_USER_ID", 123456), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5)

        assert mock_send_msg.call_count == 3  # 1 admin pitch + 1 public teaser + 1 vip card
        assert test_sent_file.exists()
        sent_data = json.loads(test_sent_file.read_text(encoding="utf-8"))
        assert "hash_vibe_1" in sent_data
        assert "hash_norm_1" in sent_data

        # Reset mock
        mock_send_msg.reset_mock()

        # Run 2: Simulate next workflow run with FRESH database (new runner without leads.db)
        # but with the saved sent_hashes.json
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            # Re-scraped the same leads into clean DB (posted=0, admin_notified=0)
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 0)
                """,
                ("Vibecode Gig 1", "Startup A", "https://example.com/vibe1", "hash_vibe_1", "python", "$100", "hn_freelance", "content1")
            )
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
                """,
                ("Normal Lead 1", "Company B", "https://example.com/norm1", "hash_norm_1", "backend", "$120,000", "remotive", "content2")
            )
            await conn.commit()
        finally:
            await conn.close()

        with patch("src.publisher.Bot", return_value=mock_bot_instance), \
             patch("src.publisher.settings.ADMIN_USER_ID", 123456), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5)

        # STRICT VERIFICATION: 0 messages sent because hashes match sent_hashes.json
        assert mock_send_msg.call_count == 0

    asyncio.run(_test())


def test_publisher_limit_applied_after_sent_hashes_filter(tmp_path, monkeypatch):
    """Regression test: LIMIT must be applied AFTER filtering out leads already in sent_hashes.json."""
    import asyncio
    from unittest.mock import AsyncMock, patch
    from src.db import init_db, get_connection

    test_sent_file = tmp_path / "sent_hashes.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            for i in range(1, 9):
                await conn.execute(
                    """
                    INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
                    """,
                    (
                        f"Lead {i}",
                        f"Company {i}",
                        f"https://example.com/lead/{i}",
                        f"hash_lead_{i}",
                        "python",
                        "$100,000",
                        "remotive",
                        f"content {i}",
                    ),
                )
            await conn.commit()
        finally:
            await conn.close()

        # First 5 leads are already in sent_hashes.json; leads 6..8 are new
        save_sent_hashes({f"hash_lead_{i}" for i in range(1, 6)})

        mock_send_msg = AsyncMock()
        mock_bot_instance = AsyncMock()
        mock_bot_instance.send_message = mock_send_msg
        mock_bot_instance.session.close = AsyncMock()

        with patch("src.publisher.Bot", return_value=mock_bot_instance), \
             patch("src.publisher.settings.ADMIN_USER_ID", None), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5)

        # Leads 6, 7, 8 -> 3 leads * (1 public teaser + 1 VIP card) = 6 messages
        assert mock_send_msg.call_count == 6
        sent_texts = [call.kwargs["text"] for call in mock_send_msg.call_args_list]
        joined = "\n".join(sent_texts)
        for i in range(6, 9):
            assert f"Lead {i}" in joined
        for i in range(1, 6):
            assert f"Lead {i}" not in joined

        saved = load_sent_hashes()
        for i in range(1, 9):
            assert f"hash_lead_{i}" in saved

    asyncio.run(_test())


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

    # Empty WEBHOOK_SECRET in settings should also reject with 403
    with patch("src.bot.settings.WEBHOOK_SECRET", ""):
        response_empty_secret = client.post(
            "/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "some_token"},
            json={"update_id": 100},
        )
        assert response_empty_secret.status_code == 403

    # Correct secret token should pass
    response_valid = client.post(
        "/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": settings.WEBHOOK_SECRET},
        json={"update_id": 100},
    )
    assert response_valid.status_code == 200


def test_bot_pre_checkout_query():
    async def _test():
        # 1. Valid VIP payment
        mock_vip = AsyncMock()
        mock_vip.from_user.id = 999
        mock_vip.invoice_payload = "sub_vip_30d"
        mock_vip.currency = "XTR"
        mock_vip.total_amount = settings.STARS_PRICE_SUB

        await process_pre_checkout(mock_vip)
        mock_vip.answer.assert_called_once_with(ok=True)

        # 2. Valid CSV payment
        mock_csv = AsyncMock()
        mock_csv.from_user.id = 999
        mock_csv.invoice_payload = "export_csv_leads"
        mock_csv.currency = "XTR"
        mock_csv.total_amount = settings.STARS_PRICE_CSV

        await process_pre_checkout(mock_csv)
        mock_csv.answer.assert_called_once_with(ok=True)

        # 3. Tampered amount (less than expected)
        mock_tampered_amount = AsyncMock()
        mock_tampered_amount.from_user.id = 999
        mock_tampered_amount.invoice_payload = "sub_vip_30d"
        mock_tampered_amount.currency = "XTR"
        mock_tampered_amount.total_amount = 1  # 1 Star instead of 250

        await process_pre_checkout(mock_tampered_amount)
        assert mock_tampered_amount.answer.call_args.kwargs["ok"] is False

        # 4. Tampered currency (non-XTR)
        mock_tampered_curr = AsyncMock()
        mock_tampered_curr.from_user.id = 999
        mock_tampered_curr.invoice_payload = "sub_vip_30d"
        mock_tampered_curr.currency = "USD"
        mock_tampered_curr.total_amount = settings.STARS_PRICE_SUB

        await process_pre_checkout(mock_tampered_curr)
        assert mock_tampered_curr.answer.call_args.kwargs["ok"] is False

        # 5. Test payload when ENABLE_TEST_INVOICE is False (default) -> rejected
        settings.ENABLE_TEST_INVOICE = False
        mock_test_inv = AsyncMock()
        mock_test_inv.from_user.id = 999
        mock_test_inv.invoice_payload = "test_full_access_1star"
        mock_test_inv.currency = "XTR"
        mock_test_inv.total_amount = 1

        await process_pre_checkout(mock_test_inv)
        assert mock_test_inv.answer.call_args.kwargs["ok"] is False

        # 6. Test payload when ENABLE_TEST_INVOICE is True -> approved
        settings.ENABLE_TEST_INVOICE = True
        mock_test_inv_allowed = AsyncMock()
        mock_test_inv_allowed.from_user.id = 999
        mock_test_inv_allowed.invoice_payload = "test_full_access_1star"
        mock_test_inv_allowed.currency = "XTR"
        mock_test_inv_allowed.total_amount = 1

        await process_pre_checkout(mock_test_inv_allowed)
        mock_test_inv_allowed.answer.assert_called_once_with(ok=True)
        settings.ENABLE_TEST_INVOICE = False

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
        mock_message.from_user.language_code = "ru"

        invite_mock = MagicMock()
        invite_mock.invite_link = "https://t.me/+vip_invite_mock"

        send_msg_mock = AsyncMock()
        send_doc_mock = AsyncMock()

        settings.VIP_CHANNEL_ID = "@leak_vip_channel_never_post_here"
        settings.ADMIN_LOG_CHAT_ID = "-100777888999"
        settings.ADMIN_USER_ID = 99999

        with patch("src.bot.bot.create_chat_invite_link", new=AsyncMock(return_value=invite_mock)), \
             patch("src.bot.bot.send_message", new=send_msg_mock), \
             patch("src.bot.bot.send_document", new=send_doc_mock):
            await process_successful_payment(mock_message)

        # 1. STRICT SECURITY CHECK: payment log must go to ADMIN_LOG_CHAT_ID and NEVER to VIP_CHANNEL_ID
        send_msg_mock.assert_called_once()
        log_call_args = send_msg_mock.call_args.kwargs
        assert log_call_args["chat_id"] == "-100777888999"
        assert log_call_args["chat_id"] != settings.VIP_CHANNEL_ID
        assert "123456789" in log_call_args["text"]
        assert "test_charge_stars_777" in log_call_args["text"]
        assert "sub_vip_30d" in log_call_args["text"]
        assert "250 XTR" in log_call_args["text"]

        # Verify CSV document sent
        send_doc_mock.assert_called_once()
        doc_call_args = send_doc_mock.call_args.kwargs
        assert doc_call_args["chat_id"] == 123456789
        assert doc_call_args["document"].filename == "leads_latest.csv"
        assert "Актуальный срез" in doc_call_args["caption"]

        # Verify message sent to user contains invite link in Russian
        mock_message.answer.assert_called_once()
        reply_text = mock_message.answer.call_args[0][0]
        assert "Оплата успешно получена (250 Stars)" in reply_text
        assert "https://t.me/+vip_invite_mock" in reply_text

        # 2. Check fallback to ADMIN_USER_ID when ADMIN_LOG_CHAT_ID is None (STILL NEVER VIP_CHANNEL_ID)
        settings.ADMIN_LOG_CHAT_ID = None
        settings.ADMIN_USER_ID = 888123
        send_msg_mock.reset_mock()
        mock_message.answer.reset_mock()

        with patch("src.bot.bot.create_chat_invite_link", new=AsyncMock(return_value=invite_mock)), \
             patch("src.bot.bot.send_message", new=send_msg_mock), \
             patch("src.bot.bot.send_document", new=send_doc_mock):
            await process_successful_payment(mock_message)

        send_msg_mock.assert_called_once()
        fallback_chat_id = send_msg_mock.call_args.kwargs["chat_id"]
        assert fallback_chat_id == 888123
        assert fallback_chat_id != settings.VIP_CHANNEL_ID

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


def test_bot_bilingual_interface():
    async def _test():
        # 1. get_user_lang helper
        user_ru = MagicMock(language_code="ru")
        user_ru_sub = MagicMock(language_code="ru-RU")
        user_en = MagicMock(language_code="en")
        user_es = MagicMock(language_code="es")
        user_none = MagicMock(language_code=None)

        assert get_user_lang(user_ru) == "ru"
        assert get_user_lang(user_ru_sub) == "ru"
        assert get_user_lang(user_en) == "en"
        assert get_user_lang(user_es) == "en"
        assert get_user_lang(user_none) == "en"
        assert get_user_lang(None) == "en"

        # 2. Keyboards
        kb_ru = get_main_menu_keyboard("ru")
        kb_en = get_main_menu_keyboard("en")
        assert "Подписка VIP" in kb_ru.inline_keyboard[0][0].text
        assert "Полная база CSV" in kb_ru.inline_keyboard[1][0].text
        assert "Публичный радар" in kb_ru.inline_keyboard[2][0].text

        assert "VIP Subscription" in kb_en.inline_keyboard[0][0].text
        assert "Full CSV Database" in kb_en.inline_keyboard[1][0].text
        assert "Public Radar" in kb_en.inline_keyboard[2][0].text

        # 3. /terms command
        msg_ru = AsyncMock()
        msg_ru.from_user.language_code = "ru"
        await handle_terms(msg_ru)
        assert "Условия предоставления услуг" in msg_ru.answer.call_args[0][0]

        msg_en = AsyncMock()
        msg_en.from_user.language_code = "en"
        await handle_terms(msg_en)
        assert "Terms of Service" in msg_en.answer.call_args[0][0]

        # 4. /paysupport command
        msg_ru.answer.reset_mock()
        await handle_paysupport(msg_ru)
        assert "Поддержка по оплатам" in msg_ru.answer.call_args[0][0]

        msg_en.answer.reset_mock()
        await handle_paysupport(msg_en)
        assert "Payment Support" in msg_en.answer.call_args[0][0]

        # 5. /start command
        cmd_obj = MagicMock(args=None)
        msg_ru.answer.reset_mock()
        msg_ru.from_user.first_name = "Алексей"
        await handle_start(msg_ru, cmd_obj)
        assert "Привет, Алексей!" in msg_ru.answer.call_args[0][0]
        assert "Что доступно:" in msg_ru.answer.call_args[0][0]

        msg_en.answer.reset_mock()
        msg_en.from_user.first_name = "John"
        await handle_start(msg_en, cmd_obj)
        assert "Hello, John!" in msg_en.answer.call_args[0][0]
        assert "Available options:" in msg_en.answer.call_args[0][0]

        # 6. Invoices (buy_sub and buy_csv)
        cb_ru = AsyncMock()
        cb_ru.from_user.language_code = "ru"
        await process_buy_sub(cb_ru)
        assert "VIP Подписка Lead Radar" in cb_ru.message.answer_invoice.call_args.kwargs["title"]

        cb_en = AsyncMock()
        cb_en.from_user.language_code = "en"
        await process_buy_sub(cb_en)
        assert "Lead Radar VIP Subscription" in cb_en.message.answer_invoice.call_args.kwargs["title"]

        await process_buy_csv(cb_ru)
        assert "Выгрузка полной базы" in cb_ru.message.answer_invoice.call_args.kwargs["title"]

        await process_buy_csv(cb_en)
        assert "Full Leads Database Export" in cb_en.message.answer_invoice.call_args.kwargs["title"]

        # 7. Successful payment for EN user
        mock_payment = MagicMock(
            telegram_payment_charge_id="test_charge_en_999",
            invoice_payload="sub_vip_30d",
            total_amount=250,
            currency="XTR",
        )
        msg_pay_en = AsyncMock()
        msg_pay_en.successful_payment = mock_payment
        msg_pay_en.from_user.id = 555666
        msg_pay_en.from_user.language_code = "en"

        invite_mock = MagicMock(invite_link="https://t.me/+vip_en")
        send_doc_mock = AsyncMock()

        with patch("src.bot.bot.create_chat_invite_link", new=AsyncMock(return_value=invite_mock)), \
             patch("src.bot.bot.send_message", new=AsyncMock()), \
             patch("src.bot.bot.send_document", new=send_doc_mock):
            await process_successful_payment(msg_pay_en)

        assert "Payment successfully received" in msg_pay_en.answer.call_args[0][0]
        assert "Your one-time invite link" in msg_pay_en.answer.call_args[0][0]
        assert "Latest leads database export" in send_doc_mock.call_args.kwargs["caption"]

    import asyncio
    asyncio.run(_test())


def test_bot_successful_payment_tampering():
    """Verify that payment with tampered amount or currency is strictly rejected without granting access."""
    async def _test():
        await init_db()

        # 1. Tampered amount: 1 Star instead of 250
        mock_tampered = MagicMock()
        mock_tampered.telegram_payment_charge_id = "fake_charge_tampered_123"
        mock_tampered.invoice_payload = "sub_vip_30d"
        mock_tampered.total_amount = 1
        mock_tampered.currency = "XTR"

        msg = AsyncMock()
        msg.successful_payment = mock_tampered
        msg.from_user.id = 777111
        msg.from_user.language_code = "ru"

        invite_mock = AsyncMock()
        send_doc_mock = AsyncMock()
        send_msg_mock = AsyncMock()

        with patch("src.bot.bot.create_chat_invite_link", new=invite_mock), \
             patch("src.bot.bot.send_message", new=send_msg_mock), \
             patch("src.bot.bot.send_document", new=send_doc_mock):
            await process_successful_payment(msg)

        # Must NOT generate invite link or send CSV
        assert not invite_mock.called
        assert not send_doc_mock.called
        # Must notify user about validation error
        msg.answer.assert_called_once()
        assert "Ошибка валидации платежа" in msg.answer.call_args[0][0]

        # 2. Tampered currency: USD instead of XTR
        mock_tampered_curr = MagicMock()
        mock_tampered_curr.telegram_payment_charge_id = "fake_charge_tampered_curr"
        mock_tampered_curr.invoice_payload = "export_csv_leads"
        mock_tampered_curr.total_amount = 100
        mock_tampered_curr.currency = "USD"

        msg_en = AsyncMock()
        msg_en.successful_payment = mock_tampered_curr
        msg_en.from_user.id = 777222
        msg_en.from_user.language_code = "en"

        with patch("src.bot.bot.create_chat_invite_link", new=invite_mock), \
             patch("src.bot.bot.send_message", new=send_msg_mock), \
             patch("src.bot.bot.send_document", new=send_doc_mock):
            await process_successful_payment(msg_en)

        assert not invite_mock.called
        assert not send_doc_mock.called
        msg_en.answer.assert_called_once()
        assert "Payment validation error" in msg_en.answer.call_args[0][0]

    import asyncio
    asyncio.run(_test())


def test_bot_test_invoice_command():
    async def _test():
        # Case 1: Disabled by default in production (ENABLE_TEST_INVOICE = False)
        settings.ENABLE_TEST_INVOICE = False
        settings.ADMIN_USER_ID = 99999

        msg_admin = AsyncMock()
        msg_admin.from_user.id = 99999
        await handle_test_invoice(msg_admin)
        msg_admin.answer.assert_called_once_with("⛔ Тестовые инвойсы отключены в продакшене.")
        assert not msg_admin.answer_invoice.called

        msg_regular = AsyncMock()
        msg_regular.from_user.id = 11111
        await handle_test_invoice(msg_regular)
        msg_regular.answer.assert_not_called()
        assert not msg_regular.answer_invoice.called

        # Case 2: Enabled via setting (testing mode)
        settings.ENABLE_TEST_INVOICE = True

        # Non-admin silently ignored
        msg_unauth = AsyncMock()
        msg_unauth.from_user.id = 11111
        await handle_test_invoice(msg_unauth)
        msg_unauth.answer.assert_not_called()
        assert not msg_unauth.answer_invoice.called

        # Admin accepted
        msg_auth = AsyncMock()
        msg_auth.from_user.id = 99999
        await handle_test_invoice(msg_auth)

        msg_auth.answer_invoice.assert_called_once()
        inv_kwargs = msg_auth.answer_invoice.call_args.kwargs
        assert inv_kwargs["currency"] == "XTR"
        assert inv_kwargs["provider_token"] == ""
        assert inv_kwargs["prices"][0].amount == 1
        assert "1 Star" in inv_kwargs["title"]

        # Restore default
        settings.ENABLE_TEST_INVOICE = False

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


def test_extract_bounty_amount():
    assert extract_bounty_amount("Fix auth bug ($100 bounty)") == "$100"
    assert extract_bounty_amount("Need export script - $500") == "$500"
    assert extract_bounty_amount("Solana smart contract [200 USDC]") == "200 USDC"
    assert extract_bounty_amount("Arbitrum bridge reward: 500 USDT") == "500 USDT"
    assert extract_bounty_amount("Bug bounty: $1,500 for critical RCE") == "$1,500"
    assert extract_bounty_amount("No bounty specified here") is None


def test_scraper_fetch_hn_algolia_and_github_bounty():
    from src.scraper import fetch_hn_algolia, fetch_github_bounty
    import asyncio
    import httpx

    async def _test():
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        recorded_urls = []

        # Mock HN Algolia
        mock_hn_resp = MagicMock()
        mock_hn_resp.status_code = 200
        mock_hn_resp.json.return_value = {
            "hits": [
                {
                    "objectID": "99901",
                    "comment_text": "<p>SEEKING FREELANCER: Need a Python dev to build a Telegram bot &amp; web scraper. Budget: $1,500.</p>",
                    "author": "hn_founder",
                },
                {
                    "objectID": "99902",
                    "comment_text": "<p>Just replying to your comment about tech stack.</p>",
                    "author": "random_user",
                },
            ]
        }

        # Mock GitHub Bounty
        mock_gh_resp = MagicMock()
        mock_gh_resp.status_code = 200
        mock_gh_resp.json.return_value = {
            "items": [
                {
                    "title": "Add exporter module ($250 bounty)",
                    "html_url": "https://github.com/org/repo/issues/10",
                    "body": "Looking for help building automated pipeline",
                    "repository_url": "https://api.github.com/repos/org/repo",
                    "comments": 2,
                },
                {
                    "title": "Fix swap routing algorithm",
                    "html_url": "https://github.com/crypto/defi/issues/11",
                    "body": "Reward is 200 USDC upon merge",
                    "repository_url": "https://api.github.com/repos/crypto/defi",
                    "comments": 0,
                },
                {
                    "title": "Popular issue ($500 bounty)",
                    "html_url": "https://github.com/org/popular/issues/12",
                    "body": "High competition issue",
                    "repository_url": "https://api.github.com/repos/org/popular",
                    "comments": 6,  # Should be excluded (comments >= 5)
                },
                {
                    "title": "Deploy on test network faucet ($300 bounty)",
                    "html_url": "https://github.com/org/testnet/issues/13",
                    "body": "Testnet faucet script practice money",
                    "repository_url": "https://api.github.com/repos/org/testnet",
                    "comments": 1,  # Should be excluded (testnet/faucet/demo)
                },
                {
                    "title": "Build automation bot ($400 bounty)",
                    "html_url": "https://github.com/IES-BoilerRoom/app/issues/14",
                    "body": "Python bot for IES-BoilerRoom",
                    "repository_url": "https://api.github.com/repos/IES-BoilerRoom/app",
                    "comments": 0,  # Should be excluded (blacklisted org IES-BoilerRoom)
                },
            ]
        }

        async def _mock_get(url, **kwargs):
            recorded_urls.append(url)
            if "algolia" in url:
                return mock_hn_resp
            elif "github.com" in url:
                return mock_gh_resp
            return MagicMock(status_code=404)

        mock_client.get.side_effect = _mock_get

        hn_leads = await fetch_hn_algolia(mock_client)
        # Verify numericFilters is in the Algolia URL
        assert any("numericFilters=created_at_i>" in u for u in recorded_urls)
        # Verify only the comment with SEEKING FREELANCER was included
        assert len(hn_leads) == 1
        assert hn_leads[0]["source"] == "hn_freelance"
        assert hn_leads[0]["is_vibecode_gig"] == 1
        assert "https://news.ycombinator.com/item?id=99901" in hn_leads[0]["url"]

        gh_leads = await fetch_github_bounty(mock_client)
        # Verify GitHub URL searches with label:bounty
        assert any("label:bounty" in u for u in recorded_urls)
        # Verify 4 items -> 2 accepted, 2 excluded (comments >= 5 and testnet/faucet)
        assert len(gh_leads) == 2
        # Verify extracted budgets
        assert gh_leads[0]["budget"] == "$250"
        assert gh_leads[1]["budget"] == "200 USDC"
        assert gh_leads[0]["source"] == "github_bounty"
        assert gh_leads[0]["is_vibecode_gig"] == 1
        assert gh_leads[0]["url"] == "https://github.com/org/repo/issues/10"

    asyncio.run(_test())


def test_ru_freelance_budget_and_filter():
    assert extract_ru_budget("Нужен бот (Бюджет: 50 000 &#8381;, для всех)") is None
    assert extract_ru_budget("Нужен бот (Бюджет: 50 000 ₽, для всех)") == "50 000 ₽"
    assert extract_ru_budget("Парсер сайта за 15000 руб.") == "15000 руб."
    assert extract_ru_budget("Лендинг без бюджета") is None

    # RU vibecode filter
    assert is_vibecode_gig("Разработать Telegram бота на Python", source="kwork")
    assert is_vibecode_gig("Сделать парсинг маркетплейсов", text="Через API и FastAPI", source="kwork")
    assert is_vibecode_gig("Автоматизация воронки с ИИ", text="Интеграция нейросети и вебхуков", source="tg_freelance")
    assert is_vibecode_gig("Быстрый MVP лендинг", source="weblancer")
    assert not is_vibecode_gig("Дизайн визитки в CorelDraw", text="Нужен макет для печати", source="kwork")
    assert not is_vibecode_gig("Водитель на доставку", text="Развоз по городу", source="kwork")
    assert not is_vibecode_gig("Работа с документами", text="Для компании и продвижении", source="kwork")
    assert not is_vibecode_gig("Снять видео для рекламы бота", source="kwork")
    assert not is_vibecode_gig("Настроить таргет для AI сервиса", source="kwork")
    assert not is_vibecode_gig("Обзвон клиентов по базе", text="Нужен скрипт", source="kwork")


def test_ru_pitch_template_and_routing_isolation(tmp_path, monkeypatch):
    import asyncio
    import json
    import httpx

    test_sent_file = tmp_path / "sent_hashes_ru.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            await conn.commit()
        finally:
            await conn.close()

        state_data = {
            "wantsListData": {
                "wants": [
                    {
                        "id": 999001,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Нужен Telegram бот для заявок",
                        "description": "Требуется бот на Python и FastAPI с вебхуком.",
                        "priceLimit": "25000.00",
                        "user": {"username": "client_one"},
                    },
                    {
                        "id": 999002,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Парсер товаров с сайта",
                        "description": "Сбор каталога в CSV.",
                        "priceLimit": None,
                        "user": {"username": "client_two"},
                    },
                    {
                        "id": 999003,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Нарисовать логотип кофейни",
                        "description": "Векторная графика.",
                        "priceLimit": "3000.00",
                        "user": {"username": "client_three"},
                    },
                ]
            }
        }
        kwork_html = f"<html><script>window.stateData = {json.dumps(state_data, ensure_ascii=False)};</script></html>"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = kwork_html
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)

        kwork_leads = await fetch_kwork(mock_client)
        assert len(kwork_leads) == 2
        assert kwork_leads[0]["title"] == "Нужен Telegram бот для заявок"
        assert kwork_leads[0]["budget"] == "25000 ₽"
        assert kwork_leads[0]["source"] == "kwork"
        assert kwork_leads[0]["url"] == "https://kwork.ru/projects/999001/view"
        assert kwork_leads[0]["is_vibecode_gig"] == 1
        assert kwork_leads[1]["budget"] == "Договорная"
        assert "/ yr" not in kwork_leads[1]["budget"]

        # Verify compact RU alert text (no pitch template)
        pitch = build_vibecode_pitch_text(kwork_leads[0])
        assert "<b>Нужен Telegram бот для заявок</b>" in pitch
        assert "25000 ₽" in pitch
        assert "kwork" in pitch
        assert "Шаблон отклика" not in pitch
        assert "Здравствуйте! Увидел вашу задачу" not in pitch

        # Save to DB and verify strict isolation from public/VIP and SEO site
        await save_leads_to_db(kwork_leads)
        assert await fetch_unposted_leads(limit=10) == []
        assert await seo_fetch_all_leads() == []

        # Verify publish_leads sends RU leads ONLY to ADMIN_USER_ID DM with inline button
        mock_send_msg = AsyncMock()
        mock_bot_instance = AsyncMock()
        mock_bot_instance.send_message = mock_send_msg
        mock_bot_instance.session.close = AsyncMock()

        with patch("src.publisher.Bot", return_value=mock_bot_instance), \
             patch("src.publisher.settings.ADMIN_USER_ID", 123456), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5)

        assert mock_send_msg.call_count == 2
        for call in mock_send_msg.call_args_list:
            assert call.kwargs["chat_id"] == 123456
            assert "<tg-emoji" in call.kwargs["text"]
            assert "Шаблон" not in call.kwargs["text"]
            assert call.kwargs["reply_markup"].inline_keyboard[0][0].text == "Открыть заказ ↗"

    asyncio.run(_test())


def test_fl_only_radar_mode(tmp_path, monkeypatch):
    import asyncio
    from src.scraper import scrape_and_update

    test_sent_file = tmp_path / "sent_hashes_fl_only.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 0)
                """,
                (
                    "Need Telegram Bot",
                    "RemoteCo",
                    "https://example.com/en-bot",
                    "hash_en_bot",
                    "python",
                    "$1000",
                    "reddit_forhire",
                    "Build a bot",
                ),
            )
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 0)
                """,
                (
                    "Нужен парсер на Python",
                    "Kwork Заказчик",
                    "https://kwork.ru/projects/999111/view",
                    "hash_kwork_parser",
                    "python",
                    "15 000 ₽",
                    "kwork",
                    "Парсер каталога",
                ),
            )
            await conn.commit()
        finally:
            await conn.close()

        with patch("src.scraper.fetch_kwork", new_callable=AsyncMock, return_value=[]), \
             patch("src.scraper.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.scraper.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[]):
            stats = await scrape_and_update(fl_only=True)
            assert stats["fetched_total"] == 0
            assert stats["csv_path"] == ""

        mock_send_msg = AsyncMock()
        mock_bot_instance = AsyncMock()
        mock_bot_instance.send_message = mock_send_msg
        mock_bot_instance.session.close = AsyncMock()

        with patch("src.publisher.Bot", return_value=mock_bot_instance), \
             patch("src.publisher.settings.ADMIN_USER_ID", 123456), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5, fl_only=True)

        assert mock_send_msg.call_count == 1
        assert mock_send_msg.call_args.kwargs["chat_id"] == 123456
        assert "Нужен парсер на Python" in mock_send_msg.call_args.kwargs["text"]

    asyncio.run(_test())


def test_fetch_telegram_public_channels(tmp_path, monkeypatch):
    """Verify t.me/s/<channel> parsing, 48h freshness filter, corporate/senior/middle exclusion, and RU DM-only isolation."""
    import asyncio
    import httpx
    from datetime import datetime, timezone, timedelta
    from src.scraper import fetch_telegram_public_channels, save_leads_to_db
    from src.publisher import fetch_unposted_leads, fetch_unnotified_vibecode_leads, build_vibecode_pitch_text
    from src.seo_builder import fetch_all_leads as seo_fetch_all_leads

    now = datetime.now(timezone.utc)
    fresh_dt = (now - timedelta(hours=3)).isoformat()
    old_dt = (now - timedelta(hours=72)).isoformat()

    mock_html = f"""
    <html><body>
      <div class="tgme_widget_message_wrap js-widget_message_wrap">
        <div class="tgme_widget_message js-widget_message" data-post="job_python/101">
          <div class="tgme_widget_message_text js-message_text">Нужен Telegram бот для приёма заявок<br>Стек: Python, FastAPI<br>Бюджет: 30 000 ₽</div>
          <div class="tgme_widget_message_footer">
            <a class="tgme_widget_message_date" href="https://t.me/job_python/101"><time datetime="{fresh_dt}"></time></a>
          </div>
        </div>
      </div>
      <div class="tgme_widget_message_wrap js-widget_message_wrap">
        <div class="tgme_widget_message js-widget_message" data-post="job_python/102">
          <div class="tgme_widget_message_text js-message_text">Ищем Middle / Senior Python разработчика на фулл-тайм<br>Telegram бот и API</div>
          <div class="tgme_widget_message_footer">
            <a class="tgme_widget_message_date" href="https://t.me/job_python/102"><time datetime="{fresh_dt}"></time></a>
          </div>
        </div>
      </div>
      <div class="tgme_widget_message_wrap js-widget_message_wrap">
        <div class="tgme_widget_message js-widget_message" data-post="job_python/100">
          <div class="tgme_widget_message_text js-message_text">Старый парсер на Python за 15 000 ₽</div>
          <div class="tgme_widget_message_footer">
            <a class="tgme_widget_message_date" href="https://t.me/job_python/100"><time datetime="{old_dt}"></time></a>
          </div>
        </div>
      </div>
    </body></html>
    """

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            await conn.commit()
        finally:
            await conn.close()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)

        tg_leads = await fetch_telegram_public_channels(mock_client, channels=["job_python"])
        assert len(tg_leads) == 1
        lead = tg_leads[0]
        assert lead["title"] == "Нужен Telegram бот для приёма заявок"
        assert lead["url"] == "https://t.me/job_python/101"
        assert lead["budget"] == "30 000 ₽"
        assert lead["source"] == "tg_freelance"
        assert lead["posted"] == 1
        assert lead["is_vibecode_gig"] == 1

        pitch = build_vibecode_pitch_text(lead)
        assert "<b>Нужен Telegram бот для приёма заявок</b>" in pitch
        assert "Шаблон отклика" not in pitch
        assert "Здравствуйте! Увидел вашу задачу" not in pitch

        await save_leads_to_db(tg_leads)
        assert await fetch_unposted_leads(limit=10) == []
        assert await seo_fetch_all_leads() == []
        fl_radar_leads = await fetch_unnotified_vibecode_leads(limit=10, fl_only=True)
        assert len(fl_radar_leads) == 1
        assert fl_radar_leads[0]["source"] == "tg_freelance"

    asyncio.run(_test())


def test_non_it_role_and_ru_exclusions():
    from src.scraper import is_non_it_role, is_vibecode_gig

    assert is_non_it_role("Senior Legal Counsel")
    assert is_non_it_role("Corporate Attorney")
    assert is_non_it_role("Technical Recruiter")
    assert is_non_it_role("Enterprise Account Executive")
    assert is_non_it_role("Sales Representative")
    assert not is_non_it_role("Senior Python Backend Engineer")

    # RU exclusions
    for bad_title in [
        "Нужен монтаж видео для рилс",
        "Ретушь фото для сайта",
        "Настройка реклам в tiktok",
        "Ведение контекст рекламы",
        "Нужно приглашать людей в телеграм",
        "Менеджер по продажам",
        "Ищешь работу на удаленке?",
    ]:
        assert not is_vibecode_gig(bad_title, source="kwork"), f"Should exclude: {bad_title}"


def test_publisher_rate_limit_429_and_no_duplicates(tmp_path, monkeypatch):
    """Verify publisher handles Telegram 429 retry without crashing and avoids duplicates on partial failure."""
    import asyncio
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    test_sent_file = tmp_path / "sent_hashes_429.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            await conn.execute(
                """
                INSERT INTO leads (title, company, url, url_hash, stack, budget, source, raw_content, posted, is_vibecode_gig, admin_notified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
                """,
                ("C++ <Template> & Rust Lead", "Co A", "https://example.com/429-a", "hash_429_a", "rust", "$150k", "remotive", "desc <tag>"),
            )
            await conn.commit()
        finally:
            await conn.close()

        method = SendMessage(chat_id="@public", text="x")
        retry_err = TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=1)

        # Public succeeds after 1 retry; VIP fails twice -> hash MUST still be saved so public won't duplicate
        call_seq = {"n": 0}

        async def _flaky_send(**kwargs):
            call_seq["n"] += 1
            if call_seq["n"] == 1:
                raise retry_err  # 1st attempt to public -> 429
            if kwargs["chat_id"] == "@vip":
                raise retry_err  # VIP keeps failing with 429
            return MagicMock()

        mock_bot = AsyncMock()
        mock_bot.send_message = AsyncMock(side_effect=_flaky_send)
        mock_bot.session.close = AsyncMock()

        with patch("src.publisher.Bot", return_value=mock_bot), \
             patch("src.publisher.asyncio.sleep", new=AsyncMock()), \
             patch("src.publisher.settings.ADMIN_USER_ID", None), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5)

        # Public retried and succeeded (2 calls) + VIP retried and failed (2 calls) = 4 calls, no crash
        assert mock_bot.send_message.call_count == 4
        assert "hash_429_a" in load_sent_hashes()

        # Re-run on fresh DB with same lead -> 0 calls (no duplicate)
        mock_bot.send_message.reset_mock()
        conn = await get_connection()
        try:
            await conn.execute("UPDATE leads SET posted = 0 WHERE url_hash = 'hash_429_a'")
            await conn.commit()
        finally:
            await conn.close()

        with patch("src.publisher.Bot", return_value=mock_bot), \
             patch("src.publisher.asyncio.sleep", new=AsyncMock()), \
             patch("src.publisher.settings.ADMIN_USER_ID", None), \
             patch("src.publisher.settings.PUBLIC_CHANNEL_ID", "@public"), \
             patch("src.publisher.settings.VIP_CHANNEL_ID", "@vip"):
            await publish_leads(dry_run=False, limit=5)

        assert mock_bot.send_message.call_count == 0

    asyncio.run(_test())


def test_bot_cold_start_empty_db_deeplink_and_payment():
    """Verify deep-link /start lead_<id> and VIP/CSV successful_payment work on completely empty DB (Render cold start)."""
    import asyncio

    async def _test():
        await init_db()
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            await conn.execute("DELETE FROM payments")
            await conn.commit()
        finally:
            await conn.close()

        _CSV_CACHE["data"] = None
        _CSV_CACHE["timestamp"] = None

        # 1. Deep-link lead_9999 on empty DB -> graceful fallback demo lead with VIP/CSV keyboard
        msg = AsyncMock()
        msg.from_user.first_name = "Alex"
        msg.from_user.language_code = "en"
        cmd_obj = MagicMock(args="lead_9999")

        await handle_start(msg, cmd_obj)
        msg.answer.assert_called_once()
        reply_text = msg.answer.call_args[0][0]
        assert "Fresh demo lead" in reply_text
        assert "Direct Contact" in reply_text
        assert msg.answer.call_args.kwargs["reply_markup"] is not None

        # 2. Reset DB to empty again & test successful_payment (CSV + VIP) on cold start
        conn = await get_connection()
        try:
            await conn.execute("DELETE FROM leads")
            await conn.commit()
        finally:
            await conn.close()
        _CSV_CACHE["data"] = None
        _CSV_CACHE["timestamp"] = None

        mock_payment = MagicMock(
            telegram_payment_charge_id="cold_start_charge_001",
            invoice_payload="export_csv_leads",
            total_amount=settings.STARS_PRICE_CSV,
            currency="XTR",
        )
        pay_msg = AsyncMock()
        pay_msg.successful_payment = mock_payment
        pay_msg.from_user.id = 424242
        pay_msg.from_user.language_code = "ru"

        send_doc_mock = AsyncMock()
        send_msg_mock = AsyncMock()

        with patch("src.bot.bot.send_document", new=send_doc_mock), \
             patch("src.bot.bot.send_message", new=send_msg_mock), \
             patch("src.bot.settings.ADMIN_LOG_CHAT_ID", None), \
             patch("src.bot.settings.ADMIN_USER_ID", 111222), \
             patch("src.bot.settings.VIP_CHANNEL_ID", "@vip_chan"), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", "@pub_chan"):
            await process_successful_payment(pay_msg)

        # CSV must be built from SEED_LEADS without KeyError and sent to user
        send_doc_mock.assert_called_once()
        csv_data = send_doc_mock.call_args.kwargs["document"].data.decode("utf-8")
        assert "Apex Protocol Labs" in csv_data
        # Audit log sent to admin, never VIP/Public
        send_msg_mock.assert_called_once()
        assert send_msg_mock.call_args.kwargs["chat_id"] == 111222

    asyncio.run(_test())


def test_fetch_kwork_and_stop_words_filter():
    import asyncio
    import json
    import httpx

    # 1. Stop-word filter: case-insensitive across title + description for all radar sources
    for sw in RADAR_STOP_WORDS:
        upper_sw = sw.upper()
        assert has_radar_stop_words(f"Нужен бот под {upper_sw}")
        assert has_radar_stop_words("Python скрипт", f"Интеграция с {sw} и API")
        assert not is_vibecode_gig(
            f"Разработка бота ({upper_sw})",
            text="Python FastAPI",
            source="kwork",
        )
        assert not is_vibecode_gig(
            "Автоматизация на Python",
            text=f"Работаем с {upper_sw} сайтом",
            source="tg_freelance",
        )

    assert not has_radar_stop_words("Telegram бот на Python", "Интеграция с FastAPI и PostgreSQL")

    async def _test():
        state_data = {
            "wantsListData": {
                "wants": [
                    {
                        "id": 3250001,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Telegram бот на Python",
                        "description": "Сделать бота; вебхуки и API.",
                        "priceLimit": "5000.00",
                        "user": {"username": "py_client"},
                    },
                    {
                        "id": 3250002,
                        "status": "archive",
                        "isWantActive": False,
                        "isWantArchive": True,
                        "name": "Архивный бот на Python",
                        "description": "Уже закрыт.",
                        "priceLimit": "3000.00",
                    },
                    {
                        "id": 3250003,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Скрипт интеграции сайта",
                        "description": "Нужен скрипт для Тильды и Битрикс.",
                        "priceLimit": "2000.00",
                    },
                    {
                        "id": 3250004,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Парсер криптобиржи на Python",
                        "description": "Сбор данных с биржи.",
                        "priceLimit": "4000.00",
                    },
                ]
            }
        }
        kwork_html = f"<html><script>window.stateData = {json.dumps(state_data, ensure_ascii=False)};</script></html>"
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=200, text=kwork_html))

        leads = await fetch_kwork(mock_client)
        assert len(leads) == 1
        assert leads[0]["url"] == "https://kwork.ru/projects/3250001/view"
        assert leads[0]["budget"] == "5000 ₽"
        assert leads[0]["company"] == "Kwork (py_client)"
        assert leads[0]["source"] == "kwork"

        # Soft fallback on non-200
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=403, text="Forbidden"))
        assert await fetch_kwork(mock_client) == []

    asyncio.run(_test())


def test_kwork_metrics_parsing_filter_and_card_format():
    """Verify parsing of hire_rate, projects_count, offers_count, smart auto-filter, and card formatting."""
    import asyncio
    import json
    import httpx
    from src.scraper import _extract_kwork_metrics, should_skip_kwork_order

    # 1. Direct unit checks for should_skip_kwork_order
    assert should_skip_kwork_order(hire_rate=0, projects_count=3, offers_count=5) is True
    assert should_skip_kwork_order(hire_rate=0, projects_count=10, offers_count=0) is True
    assert should_skip_kwork_order(hire_rate=50, projects_count=5, offers_count=16) is True
    assert should_skip_kwork_order(hire_rate=None, projects_count=None, offers_count=20) is True

    # Boundary & missing-field cases must NOT be dropped
    assert should_skip_kwork_order(hire_rate=0, projects_count=2, offers_count=15) is False
    assert should_skip_kwork_order(hire_rate=10, projects_count=3, offers_count=15) is False
    assert should_skip_kwork_order(hire_rate=None, projects_count=5, offers_count=5) is False
    assert should_skip_kwork_order(hire_rate=0, projects_count=None, offers_count=None) is False
    assert should_skip_kwork_order(hire_rate=None, projects_count=None, offers_count=None) is False

    # 2. Direct metric extraction check
    sample_want = {
        "kwork_count": 7,
        "user": {"username": "buyer1", "data": {"wants_count": "4", "wants_hired_percent": "75"}},
    }
    assert _extract_kwork_metrics(sample_want) == {
        "hire_rate": 75,
        "projects_count": 4,
        "offers_count": 7,
    }
    assert _extract_kwork_metrics({"kwork_count": "bad", "user": {"data": {"wants_count": "", "wants_hired_percent": None}}}) == {
        "hire_rate": None,
        "projects_count": None,
        "offers_count": None,
    }

    async def _test():
        state_data = {
            "wantsListData": {
                "wants": [
                    {
                        # Good order: 75% hire rate, 4 projects, 7 offers -> KEEP
                        "id": 4001001,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Telegram бот на Python",
                        "description": "Нужен бот для CRM и API.",
                        "priceLimit": "15000.00",
                        "kwork_count": 7,
                        "user": {
                            "username": "good_buyer",
                            "data": {"wants_count": "4", "wants_hired_percent": "75"},
                        },
                    },
                    {
                        # Free-idea collector: projects >= 3 and hire_rate == 0 -> SKIP
                        "id": 4001002,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Скрипт парсинга на Python",
                        "description": "Парсер каталога товаров.",
                        "priceLimit": "20000.00",
                        "kwork_count": 2,
                        "user": {
                            "username": "idea_collector",
                            "data": {"wants_count": "3", "wants_hired_percent": "0"},
                        },
                    },
                    {
                        # Too crowded: offers_count > 15 -> SKIP
                        "id": 4001003,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Автоматизация Telegram бота",
                        "description": "Интеграция вебхуков на FastAPI.",
                        "priceLimit": "30000.00",
                        "kwork_count": 16,
                        "user": {
                            "username": "crowded_buyer",
                            "data": {"wants_count": "10", "wants_hired_percent": "90"},
                        },
                    },
                    {
                        # Missing metrics -> MUST NOT be dropped
                        "id": 4001004,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "FastAPI микросервис и бот",
                        "description": "Бэкенд на Python.",
                        "priceLimit": "12000.00",
                        "user": {"username": "no_metrics_buyer"},
                    },
                ]
            }
        }
        kwork_html = f"<html><script>window.stateData = {json.dumps(state_data, ensure_ascii=False)};</script></html>"
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=200, text=kwork_html))

        leads = await fetch_kwork(mock_client)
        assert len(leads) == 2
        assert [l["url"] for l in leads] == [
            "https://kwork.ru/projects/4001001/view",
            "https://kwork.ru/projects/4001004/view",
        ]

        good = leads[0]
        assert good["hire_rate"] == 75
        assert good["projects_count"] == 4
        assert good["offers_count"] == 7

        card = build_vibecode_pitch_text(good)
        assert "📊 Нанято: 75% (проектов: 4) · Откликов: 7" in card

        no_metrics = leads[1]
        assert no_metrics["hire_rate"] is None
        assert no_metrics["projects_count"] is None
        assert no_metrics["offers_count"] is None
        assert "📊 Нанято: ?% (проектов: ?) · Откликов: ?" in build_vibecode_pitch_text(no_metrics)

        partial_metrics = dict(no_metrics, hire_rate=50, offers_count=4)
        assert "📊 Нанято: 50% (проектов: ?) · Откликов: 4" in build_vibecode_pitch_text(partial_metrics)

    asyncio.run(_test())


def test_new_academic_radar_stop_words():
    """Verify academic & crypto/finance stop words including inflected forms and tg_freelance filtering."""
    import asyncio
    from datetime import datetime, timezone
    import httpx
    from src.scraper import fetch_telegram_public_channels

    for word in (
        "магистратура",
        "магистратуры",
        "аспирантура",
        "аспирантуре",
        "стипендия",
        "стипендии",
        "университет",
        "арбитраж",
        "криптовалют",
        "минфин",
        "семизначные",
    ):
        assert has_radar_stop_words(f"Python бот для {word}")
        assert has_radar_stop_words("Telegram бот", f"Нужна помощь: {word.upper()}")
        assert not is_vibecode_gig("Разработать Telegram бота", text=f"Проект для {word}", source="kwork")
        assert not is_vibecode_gig(f"Скрипт на Python ({word})", source="tg_freelance")

    now_iso = datetime.now(timezone.utc).isoformat()
    tg_html = f"""
    <html><body>
      <div class="tgme_widget_message" data-post="chan/1">
        <div class="tgme_widget_message_text">Магистратура и аспирантура: нужен бот на Python</div>
        <a class="tgme_widget_message_date" href="https://t.me/chan/1"><time datetime="{now_iso}"></time></a>
      </div>
      <div class="tgme_widget_message" data-post="chan/2">
        <div class="tgme_widget_message_text">Нужен скрипт для арбитража криптовалют, семизначный оборот, без Минфин</div>
        <a class="tgme_widget_message_date" href="https://t.me/chan/2"><time datetime="{now_iso}"></time></a>
      </div>
      <div class="tgme_widget_message" data-post="chan/3">
        <div class="tgme_widget_message_text">Нужен Telegram бот на Python для CRM, бюджет 15000 ₽</div>
        <a class="tgme_widget_message_date" href="https://t.me/chan/3"><time datetime="{now_iso}"></time></a>
      </div>
    </body></html>
    """

    async def _test_tg():
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=200, text=tg_html))
        leads = await fetch_telegram_public_channels(mock_client, channels=["chan"])
        assert len(leads) == 1
        assert leads[0]["url"] == "https://t.me/chan/3"
        assert leads[0]["source"] == "tg_freelance"

    asyncio.run(_test_tg())


def test_bot_background_fl_radar_silent_first_pass_and_alert_on_second(tmp_path, monkeypatch):
    """Verify silent warmup pass populates seen_ids without DM spam, and 2nd pass sends only new leads."""
    import asyncio
    from src.bot import run_fl_radar_cycle

    test_sent_file = tmp_path / "sent_hashes_bg.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    lead_1 = {
        "title": "Telegram бот на Python",
        "company": "Kwork (buyer1)",
        "url": "https://kwork.ru/projects/500001/view",
        "url_hash": compute_url_hash("https://kwork.ru/projects/500001/view"),
        "stack": "python",
        "budget": "10000 ₽",
        "source": "kwork",
        "raw_content": "Сделать бота",
        "is_vibecode_gig": 1,
        "posted": 1,
        "hire_rate": 80,
        "projects_count": 5,
        "offers_count": 3,
    }
    lead_2 = {
        "title": "Новый парсер на Python",
        "company": "Kwork (buyer2)",
        "url": "https://kwork.ru/projects/500002/view",
        "url_hash": compute_url_hash("https://kwork.ru/projects/500002/view"),
        "stack": "python",
        "budget": "20000 ₽",
        "source": "kwork",
        "raw_content": "Сделать парсер",
        "is_vibecode_gig": 1,
        "posted": 1,
        "hire_rate": 100,
        "projects_count": 2,
        "offers_count": 1,
    }

    async def _test():
        seen_ids = set()
        mock_bot = AsyncMock()
        mock_bot.send_message = AsyncMock()

        # Pass 1 (silent): loads lead_1 into seen_ids, sends 0 messages
        with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[lead_1]), \
             patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.settings.ADMIN_USER_ID", 123456), \
             patch("src.bot.settings.VIP_CHANNEL_ID", ""), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", ""), \
             patch("src.bot.asyncio.sleep", new=AsyncMock()):
            sent_1 = await run_fl_radar_cycle(seen_ids=seen_ids, silent=True, bot_instance=mock_bot)

        assert sent_1 == 0
        assert mock_bot.send_message.call_count == 0
        assert lead_1["url_hash"] in seen_ids

        # Pass 2 (live): lead_1 is skipped, only lead_2 is sent to VIP with metrics line (no admin DM)
        with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[lead_1, lead_2]), \
             patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.settings.ADMIN_USER_ID", 123456), \
             patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", ""), \
             patch("src.bot.asyncio.sleep", new=AsyncMock()):
            sent_2 = await run_fl_radar_cycle(seen_ids=seen_ids, silent=False, bot_instance=mock_bot)

        assert sent_2 == 1
        assert mock_bot.send_message.call_count == 1
        assert mock_bot.send_message.call_args.kwargs["chat_id"] == "-100999888777"
        sent_text = mock_bot.send_message.call_args.kwargs["text"]
        assert "Новый парсер на Python" in sent_text
        assert "Нанято: 100% (проектов: 2) · Откликов: 1" in sent_text
        assert lead_2["url_hash"] in seen_ids

    asyncio.run(_test())


def test_anti_scam_radar_stop_words():
    """Verify anti-scam stop words filter out scam orders in title/description for Kwork & TG."""
    import asyncio
    from datetime import datetime, timezone
    import json
    import httpx
    from src.scraper import fetch_telegram_public_channels

    scam_phrases = (
        "видеокарта RTX 4090",
        "модель вашей видеокарты",
        "Скорость Интернета от 100 Мбит",
        "проверить скорость дома",
        "стриминг-студия",
        "продакшн-студия",
        "возможностей вашего пк",
        "бесплатный вебинар по Python",
        "курс от Хекслет",
    )
    for phrase in scam_phrases:
        assert has_radar_stop_words(f"Python бот: {phrase}")
        assert has_radar_stop_words("Telegram бот", f"Укажите {phrase.upper()}")
        assert not is_vibecode_gig("Разработать Telegram бота", text=f"Напишите {phrase}", source="kwork")
        assert not is_vibecode_gig(f"Скрипт Python ({phrase})", source="tg_freelance")

    async def _test_sources():
        state_data = {
            "wantsListData": {
                "wants": [
                    {
                        "id": 600001,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Нужен бот на Python",
                        "description": "Пришлите модель вашей видеокарты и скорость дома.",
                        "priceLimit": "10000.00",
                    },
                    {
                        "id": 600002,
                        "status": "active",
                        "isWantActive": True,
                        "isWantArchive": False,
                        "name": "Парсер на Python и FastAPI",
                        "description": "Сбор каталога товаров в PostgreSQL.",
                        "priceLimit": "15000.00",
                    },
                ]
            }
        }
        kwork_html = f"<html><script>window.stateData = {json.dumps(state_data, ensure_ascii=False)};</script></html>"
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=200, text=kwork_html))
        kwork_leads = await fetch_kwork(mock_client)
        assert len(kwork_leads) == 1
        assert kwork_leads[0]["url"] == "https://kwork.ru/projects/600002/view"

        now_iso = datetime.now(timezone.utc).isoformat()
        tg_html = f"""
        <html><body>
          <div class="tgme_widget_message" data-post="chan/10">
            <div class="tgme_widget_message_text">Нужен Python скрипт, укажите скорость интернета и какая у вас видеокарта</div>
            <a class="tgme_widget_message_date" href="https://t.me/chan/10"><time datetime="{now_iso}"></time></a>
          </div>
          <div class="tgme_widget_message" data-post="chan/11">
            <div class="tgme_widget_message_text">Нужен Telegram бот на Python для записи клиентов, 20000 ₽</div>
            <a class="tgme_widget_message_date" href="https://t.me/chan/11"><time datetime="{now_iso}"></time></a>
          </div>
        </body></html>
        """
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=200, text=tg_html))
        tg_leads = await fetch_telegram_public_channels(mock_client, channels=["chan"])
        assert len(tg_leads) == 1
        assert tg_leads[0]["url"] == "https://t.me/chan/11"

    asyncio.run(_test_sources())


def test_html_escaping_and_reliability_fixes():
    """Verify HTML special char escaping (<, >, &), seen_ids cap, and 429/timeout handling."""
    import asyncio
    import httpx
    from src.bot import _trim_seen_ids
    from src.scraper import fetch_telegram_public_channels

    # 1. Special characters <, >, & must be escaped (not eaten) in publisher cards
    tricky_lead = {
        "title": "Парсер C++ < 5000 & > 1000 <script>alert(1)</script>",
        "company": "R&D <Lab>",
        "stack": "python & ai",
        "budget": "1000 < x < 5000 & RUB",
        "source": "kwork",
        "raw_content": "<p>Условие: x < 10 & y > 2</p>",
        "url": "https://example.com/order?id=1&ref=bot",
    }
    pitch = build_vibecode_pitch_text(tricky_lead)
    assert "&lt; 5000 &amp; &gt; 1000" in pitch
    assert "<script>" not in pitch
    assert "x &lt; 10 &amp; y &gt; 2" in pitch
    assert "<p>" not in pitch

    teaser = build_teaser_text(tricky_lead)
    assert "&lt; 5000 &amp; &gt; 1000" in teaser
    assert "1000 &lt; x &lt; 5000 &amp; RUB" in teaser

    vip = build_vip_text(tricky_lead)
    assert "&lt; 5000 &amp; &gt; 1000" in vip
    assert "x &lt; 10 &amp; y &gt; 2" in vip

    # 2. seen_ids memory cap preserves active hashes and bounds total size
    seen = {f"old_{i}" for i in range(10)}
    active = {"old_1", "old_2"}
    _trim_seen_ids(seen, active, max_size=5)
    assert len(seen) == 5
    assert active.issubset(seen)

    # 3. 429 Too Many Requests & TimeoutException must not crash and TG stops polling on 429
    async def _test_resilience():
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        mock_client.get = AsyncMock(return_value=MagicMock(status_code=429, headers={"Retry-After": "60"}, text=""))
        assert await fetch_kwork(mock_client) == []

        mock_client.get = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
        assert await fetch_kwork(mock_client) == []

        mock_client.get = AsyncMock(return_value=MagicMock(status_code=429, headers={"Retry-After": "30"}, text=""))
        tg_leads = await fetch_telegram_public_channels(mock_client, channels=["chan1", "chan2", "chan3"])
        assert tg_leads == []
        # Stopped immediately after first 429 instead of hammering remaining channels
        assert mock_client.get.call_count == 1

    asyncio.run(_test_resilience())


def test_reddit_freelance_filters():
    """Verify [Hiring]/[Task] vs [For Hire]/[Offer] and IT stack whitelist filtering."""
    from src.scraper import is_reddit_client_post, matches_reddit_stack_whitelist

    # 1. Client vs competitor tag rules
    assert is_reddit_client_post("[Hiring] Need Python scraper for e-commerce", "forhire")
    assert is_reddit_client_post("[hiring] Telegram bot developer $200", "slavelabour")
    assert is_reddit_client_post("[Task] Automate Google Sheets report ($50)", "DoneDirtCheap")
    assert is_reddit_client_post("[TASK] Build Playwright script", "slavelabour")

    assert not is_reddit_client_post("[For Hire] Senior Python Developer", "forhire")
    assert not is_reddit_client_post("For Hire: Python automation engineer", "forhire")
    assert not is_reddit_client_post("[Offer] I will build your Telegram bot", "slavelabour")
    assert not is_reddit_client_post("[OFFER] FastAPI scripts for $20", "DoneDirtCheap")
    assert is_reddit_client_post("Looking for a Python developer", "forhire")
    assert is_reddit_client_post("Need a FastAPI developer", "slavelabour")
    assert is_reddit_client_post("Seeking Telegram bot dev", "freelance_forhire")
    assert not is_reddit_client_post("Python discussion about asyncio", "forhire")

    # PythonJobs: no exception — must also have explicit hiring intent and not ForHire
    assert is_reddit_client_post("Seeking Remote Python / FastAPI contractor", "PythonJobs")
    assert is_reddit_client_post("[Hiring] LLM RAG engineer", "PythonJobs")
    assert not is_reddit_client_post("[For Hire] Python developer looking for work", "PythonJobs")
    assert not is_reddit_client_post("[ForHire] [FullRemote] Python scripts & automation", "PythonJobs")
    assert not is_reddit_client_post("Can I do my dsa in python?", "PythonJobs")

    # 2. Stack whitelist: IT/automation passes, design/video/copywriting & substring false positives rejected
    assert matches_reddit_stack_whitelist("[Hiring] Python Telegram bot", "")
    assert matches_reddit_stack_whitelist("[Task] Need data scraping", "Use Playwright or Selenium")
    assert matches_reddit_stack_whitelist("[Hiring] Automate Excel & Google Sheets", "")
    assert matches_reddit_stack_whitelist("[Hiring] Build FastAPI webhook + LLM RAG", "")

    assert not matches_reddit_stack_whitelist("[Hiring] Chatters - Weekly Pay", "Training Provided, paid daily")
    assert not matches_reddit_stack_whitelist("[Hiring] About both email lists", "Wait for reply")
    assert not matches_reddit_stack_whitelist("[Hiring] Logo design and branding", "Need Figma and Illustrator expert")
    assert not matches_reddit_stack_whitelist("[Task] Video editing for YouTube", "Paid daily, rapid delivery, both short and long form")
    assert not matches_reddit_stack_whitelist("[Hiring] SEO copywriter", "Write 5 paragraphs about travel")


def test_reddit_production_noise_regressions():
    """Verify real production noise cases ([ForHire], DSA question, Chatters/Training, [removed]) are rejected."""
    from src.scraper import _parse_reddit_posts

    posts = [
        {
            "id": "n1",
            "subreddit": "PythonJobs",
            "author": "dev_spam",
            "title": "[ForHire] [FullRemote] Python scripts and automation",
            "selftext": "I am available for freelance Python work.",
            "permalink": "/r/PythonJobs/comments/n1/forhire/",
        },
        {
            "id": "n2",
            "subreddit": "PythonJobs",
            "author": "student1",
            "title": "Can I do my dsa in python?",
            "selftext": "Preparing for interviews, wondering about Python.",
            "permalink": "/r/PythonJobs/comments/n2/dsa/",
        },
        {
            "id": "n3",
            "subreddit": "forhire",
            "author": "ofm_agency",
            "title": "[Hiring] Chatters - Weekly Pay",
            "selftext": "Training Provided. OnlyFans chatters needed.",
            "permalink": "/r/forhire/comments/n3/chatters/",
        },
        {
            "id": "n4",
            "subreddit": "slavelabour",
            "author": "ghost",
            "title": "[Hiring] AI training specialist needed",
            "selftext": "[removed]",
            "permalink": "/r/slavelabour/comments/n4/removed/",
        },
        {
            "id": "ok1",
            "subreddit": "forhire",
            "author": "real_client",
            "title": "[Hiring] Need a Python Telegram bot developer ($150)",
            "selftext": "Looking for someone to build an aiogram webhook bot.",
            "permalink": "/r/forhire/comments/ok1/tg_bot/",
        },
    ]

    parsed = _parse_reddit_posts(posts)
    assert len(parsed) == 1
    assert parsed[0]["title"] == "[Hiring] Need a Python Telegram bot developer ($150)"
    assert parsed[0]["author"] == "u/real_client"
    assert parsed[0]["budget"] == "$150"


def test_reddit_freelance_rss_parsing_card_and_resilience(tmp_path, monkeypatch):
    """Verify Reddit Atom/RSS parsing, User-Agent header, card formatting, 429/timeout resilience, and radar isolation."""
    import asyncio
    import httpx
    from src.icons import ICON_RADAR
    from src.bot import run_fl_radar_cycle
    from src.scraper import (
        REDDIT_USER_AGENT,
        fetch_reddit_freelance,
        parse_reddit_rss,
    )

    sample_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>newest submissions : forhire</title>
      <entry>
        <title>[Hiring] Build a Python Telegram bot with webhook ($300)</title>
        <link href="https://www.reddit.com/r/forhire/comments/abc123/build_python_bot/" />
        <content type="html">&lt;p&gt;Need aiogram + FastAPI bot to sync leads.&lt;/p&gt; submitted by /u/client1 [link] [comments]</content>
      </entry>
      <entry>
        <title>[For Hire] Python &amp; AI Automation Specialist</title>
        <link href="https://www.reddit.com/r/forhire/comments/abc124/for_hire_python/" />
        <content type="html">&lt;p&gt;I build Python bots and scrapers.&lt;/p&gt;</content>
      </entry>
      <entry>
        <title>[Hiring] Need minimalist logo designer ($150)</title>
        <link href="https://www.reddit.com/r/forhire/comments/abc125/logo_designer/" />
        <content type="html">&lt;p&gt;Paid quickly via PayPal, rapid turnaround.&lt;/p&gt;</content>
      </entry>
      <entry>
        <title>[Hiring] Python script for TikTok reels ($100)</title>
        <link href="https://www.reddit.com/r/forhire/comments/abc126/tiktok_stop/" />
        <content type="html">&lt;p&gt;Automate reels upload.&lt;/p&gt;</content>
      </entry>
    </feed>
    """

    parsed = parse_reddit_rss(sample_rss, "forhire")
    assert len(parsed) == 1
    lead = parsed[0]
    assert lead["source"] == "reddit_freelance"
    assert lead["company"] == "r/forhire"
    assert lead["budget"] == "$300"
    assert lead["url"] == "https://www.reddit.com/r/forhire/comments/abc123/build_python_bot/"
    assert "submitted by" not in lead["raw_content"]
    assert "aiogram + FastAPI" in lead["raw_content"]

    card = build_vibecode_pitch_text(lead)
    assert f"{ICON_RADAR} reddit (r/forhire)" in card
    assert "[Hiring] Build a Python Telegram bot with webhook ($300)" in card
    assert "aiogram + FastAPI" in card

    async def _test_fetch_and_cycle():
        # Arctic Shift API (Mirror) returns JSON posts and passes User-Agent
        arctic_payload = {
            "data": [
                {
                    "id": "abc123",
                    "subreddit": "forhire",
                    "author": "client1",
                    "title": "[Hiring] Build a Python Telegram bot ($300)",
                    "selftext": "Need aiogram + FastAPI bot.",
                    "permalink": "/r/forhire/comments/abc123/build_python_bot/",
                    "created_utc": 1733640000,
                }
            ]
        }
        stats = {}
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=200, headers={}, json=lambda: arctic_payload))
        fetched = await fetch_reddit_freelance(mock_client, subreddits=["forhire"], stats_out=stats)
        assert len(fetched) == 1
        assert fetched[0]["author"] == "u/client1"
        assert stats["status"] == "OK (Mirror)"
        assert stats["raw"] == 1 and stats["passed"] == 1
        sent_headers = mock_client.get.call_args.kwargs["headers"]
        assert sent_headers["User-Agent"] == REDDIT_USER_AGENT

        # 429 across Arctic Shift + direct fallback records HTTP 429
        stats_429 = {}
        mock_client.get = AsyncMock(return_value=MagicMock(status_code=429, headers={"Retry-After": "60"}, text=""))
        assert await fetch_reddit_freelance(mock_client, subreddits=["forhire", "slavelabour"], stats_out=stats_429) == []
        assert stats_429["status"] == "HTTP 429"

        # TimeoutException does not crash and records Timeout
        stats_to = {}
        mock_client.get = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
        assert await fetch_reddit_freelance(mock_client, subreddits=["forhire"], stats_out=stats_to) == []
        assert stats_to["status"] == "Timeout"

        # Isolation in run_fl_radar_cycle: Reddit error does not break Kwork
        test_sent_file = tmp_path / "sent_hashes_reddit.json"
        monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)
        kwork_lead = {
            "title": "Python скрипт парсинга",
            "company": "Kwork (u1)",
            "url": "https://kwork.ru/projects/999001/view",
            "url_hash": compute_url_hash("https://kwork.ru/projects/999001/view"),
            "stack": "python",
            "budget": "5000 ₽",
            "source": "kwork",
            "raw_content": "Собрать данные",
            "is_vibecode_gig": 1,
            "posted": 1,
        }
        mock_bot = AsyncMock()
        mock_bot.send_message = AsyncMock()
        seen_ids = set()
        with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[kwork_lead]), \
             patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, side_effect=RuntimeError("Reddit 429")), \
             patch("src.bot.settings.ADMIN_USER_ID", 123456), \
             patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", ""), \
             patch("src.bot.asyncio.sleep", new=AsyncMock()):
            sent = await run_fl_radar_cycle(seen_ids=seen_ids, silent=False, bot_instance=mock_bot)
        assert sent == 1
        assert kwork_lead["url_hash"] in seen_ids

    asyncio.run(_test_fetch_and_cycle())


def test_radar_vip_post_formatting_and_html_escaping():
    """Verify VIP channel radar post formats badge, escapes HTML, shows Kwork stats, and links directly."""
    from src.publisher import build_radar_vip_keyboard, build_radar_vip_text

    kwork_lead = {
        "title": "Бот Telegram < 100 & парсер A>B",
        "budget": "15000 ₽",
        "source": "kwork",
        "url": "https://kwork.ru/projects/777001/view",
        "raw_content": "Нужно сделать <script>alert(1)</script> парсер & бота. " + ("x" * 250),
        "hire_rate": 85,
        "projects_count": 12,
        "offers_count": 2,
    }
    vip_text = build_radar_vip_text(kwork_lead)
    vip_kb = build_radar_vip_keyboard(kwork_lead["url"])

    assert "⚡ Новый заказ · Kwork" in vip_text
    assert "<b>Бот Telegram &lt; 100 &amp; парсер A&gt;B</b>" in vip_text
    assert "15000 ₽" in vip_text
    assert "📊 Нанято: 85% (проектов: 12) · Откликов: 2" in vip_text
    assert "<script>" not in vip_text
    assert "..." in vip_text
    assert vip_kb is not None
    btn = vip_kb.inline_keyboard[0][0]
    assert btn.text == "🔗 Открыть заказ"
    assert btn.url == "https://kwork.ru/projects/777001/view"

    # Non-Kwork lead with empty budget -> 'По договорённости' and no Kwork metrics line
    reddit_lead = {
        "title": "[Hiring] Build FastAPI scraper",
        "budget": "Negotiable ($)",
        "source": "reddit_freelance",
        "url": "https://www.reddit.com/r/forhire/comments/abc123/hiring/",
        "raw_content": "Short spec",
    }
    reddit_text = build_radar_vip_text(reddit_lead)
    assert "⚡ Новый заказ · Reddit" in reddit_text
    assert "По договорённости" in reddit_text
    assert "📊 Нанято:" not in reddit_text

    tg_lead = {
        "title": "Нужен бот на aiogram",
        "budget": "",
        "source": "tg_freelance",
        "url": "https://t.me/job_python/123",
    }
    tg_text = build_radar_vip_text(tg_lead)
    assert "⚡ Новый заказ · Telegram" in tg_text
    assert "По договорённости" in tg_text


def test_radar_public_teaser_strips_links_and_has_vip_cta():
    """Verify public teaser hides order URL/handles/contacts and points CTA button to VIP bot."""
    from src.publisher import build_radar_public_teaser_keyboard, build_radar_public_teaser_text

    lead = {
        "title": "Сделать бота @client_boss https://kwork.ru/projects/888/view test@mail.ru",
        "budget": "25000 ₽",
        "source": "kwork",
        "url": "https://kwork.ru/projects/888/view",
        "raw_content": "Пишите в тг @secret_owner или +79991234567",
        "hire_rate": 90,
        "projects_count": 10,
        "offers_count": 4,
    }
    with patch("src.publisher.settings.BOT_USERNAME", "EarnWithAlfaBot"):
        teaser_text = build_radar_public_teaser_text(lead)
        teaser_kb = build_radar_public_teaser_keyboard()

    assert "⚡ Новый заказ · Kwork" in teaser_text
    assert "25000 ₽" in teaser_text
    assert "📊 Нанято: 90% (проектов: 10) · Откликов: 4" in teaser_text
    assert "⏱ В VIP-канале заказ вышел 20 минут назад с прямой ссылкой." in teaser_text
    assert "https://kwork.ru" not in teaser_text
    assert "@client_boss" not in teaser_text
    assert "@secret_owner" not in teaser_text
    assert "test@mail.ru" not in teaser_text
    assert "+79991234567" not in teaser_text

    btn = teaser_kb.inline_keyboard[0][0]
    assert btn.text == "🔓 Забрать ссылку и доступ к VIP"
    assert btn.url == "https://t.me/EarnWithAlfaBot?start=vip_channel"


def test_fl_radar_silent_pass_and_channel_routing_with_delayed_public(tmp_path, monkeypatch):
    """Verify silent pass sends nothing to channels, and live pass posts VIP immediately + schedules delayed public teaser."""
    import asyncio
    from src.bot import PUBLIC_DELAY_SEC, run_fl_radar_cycle

    assert PUBLIC_DELAY_SEC == 1200

    test_sent_file = tmp_path / "sent_hashes_channels.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)

    lead_1 = {
        "title": "Старый заказ на парсер",
        "company": "Kwork (old)",
        "url": "https://kwork.ru/projects/600001/view",
        "url_hash": compute_url_hash("https://kwork.ru/projects/600001/view"),
        "stack": "python",
        "budget": "8000 ₽",
        "source": "kwork",
        "raw_content": "Описание 1",
        "is_vibecode_gig": 1,
        "posted": 1,
        "hire_rate": 70,
        "projects_count": 4,
        "offers_count": 2,
    }
    lead_2 = {
        "title": "Новый заказ Telegram-бот",
        "company": "Kwork (fresh)",
        "url": "https://kwork.ru/projects/600002/view",
        "url_hash": compute_url_hash("https://kwork.ru/projects/600002/view"),
        "stack": "python",
        "budget": "18000 ₽",
        "source": "kwork",
        "raw_content": "Сделать бота с оплатой",
        "is_vibecode_gig": 1,
        "posted": 1,
        "hire_rate": 95,
        "projects_count": 8,
        "offers_count": 1,
    }

    async def _test():
        seen_ids = set()
        delayed_tasks = set()
        mock_bot = AsyncMock()
        mock_bot.send_message = AsyncMock()

        # Pass 1 (silent): zero messages to VIP, public, or admin; zero scheduled tasks
        with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[lead_1]), \
             patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.settings.ADMIN_USER_ID", 123456), \
             patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", "@dopetrovichmoney"), \
             patch("src.publisher.settings.BOT_USERNAME", "EarnWithAlfaBot"):
            sent_1 = await run_fl_radar_cycle(
                seen_ids=seen_ids,
                silent=True,
                bot_instance=mock_bot,
                public_delay_sec=0.01,
                delayed_tasks=delayed_tasks,
            )

        assert sent_1 == 0
        assert mock_bot.send_message.call_count == 0
        assert len(delayed_tasks) == 0

        # Pass 2 (live): VIP + Admin sent immediately, Public teaser scheduled in delayed_tasks
        release_public = asyncio.Event()
        sleep_calls = []
        real_sleep = asyncio.sleep

        async def _controlled_sleep(delay):
            sleep_calls.append(delay)
            if delay == PUBLIC_DELAY_SEC:
                await release_public.wait()
            else:
                await real_sleep(0)

        with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[lead_1, lead_2]), \
             patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.settings.ADMIN_USER_ID", 123456), \
             patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", "@dopetrovichmoney"), \
             patch("src.publisher.settings.BOT_USERNAME", "EarnWithAlfaBot"), \
             patch("src.bot.asyncio.sleep", side_effect=_controlled_sleep):
            sent_2 = await run_fl_radar_cycle(
                seen_ids=seen_ids,
                silent=False,
                bot_instance=mock_bot,
                public_delay_sec=PUBLIC_DELAY_SEC,
                delayed_tasks=delayed_tasks,
            )

            assert sent_2 == 1
            # VIP sent immediately, Public teaser is still pending in delayed_tasks, NO Admin DM
            assert mock_bot.send_message.call_count == 1
            assert len(delayed_tasks) == 1
            assert PUBLIC_DELAY_SEC in sleep_calls

            # Release the 20-minute timer and wait for delayed public task to complete
            release_public.set()
            await asyncio.gather(*list(delayed_tasks))

        # Task auto-discarded after completion
        assert len(delayed_tasks) == 0
        assert mock_bot.send_message.call_count == 2

        calls_by_chat = {c.kwargs["chat_id"]: c.kwargs for c in mock_bot.send_message.call_args_list}
        assert "-100999888777" in calls_by_chat
        assert "@dopetrovichmoney" in calls_by_chat
        assert 123456 not in calls_by_chat

        vip_call = calls_by_chat["-100999888777"]
        assert vip_call["disable_web_page_preview"] is True
        assert "Новый заказ · Kwork" in vip_call["text"]
        assert vip_call["reply_markup"].inline_keyboard[0][0].url == lead_2["url"]

        pub_call = calls_by_chat["@dopetrovichmoney"]
        assert pub_call["disable_web_page_preview"] is True
        assert lead_2["url"] not in pub_call["text"]
        assert "⏱ В VIP-канале заказ вышел 20 минут назад с прямой ссылкой." in pub_call["text"]
        assert pub_call["reply_markup"].inline_keyboard[0][0].url == "https://t.me/EarnWithAlfaBot?start=vip_channel"

    asyncio.run(_test())


def test_start_vip_channel_deeplink():
    """/start vip_channel returns VIP offer screen with Stars payment button and main menu back button."""
    import asyncio

    async def _test():
        msg = AsyncMock()
        msg.from_user = MagicMock()
        msg.from_user.first_name = "Иван"
        msg.from_user.language_code = "ru"
        msg.answer = AsyncMock()

        cmd_obj = MagicMock(args="vip_channel")
        await handle_start(msg, cmd_obj)

        msg.answer.assert_awaited_once()
        text = msg.answer.call_args[0][0]
        kwargs = msg.answer.call_args.kwargs
        assert "Kwork" in text
        assert "Reddit" in text
        assert "на 20 минут раньше паблика" in text
        assert str(settings.STARS_PRICE_SUB) in text

        kb = kwargs["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        assert "buy_sub" in callbacks
        assert "main_menu" in callbacks

    asyncio.run(_test())


def test_status_command_admin_only():
    """/status returns radar summary for ADMIN_USER_ID and silently ignores non-admins."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.bot import handle_status, _RADAR_STATS

    async def _test():
        non_admin_msg = AsyncMock()
        non_admin_msg.from_user = MagicMock(id=999999)
        non_admin_msg.answer = AsyncMock()

        admin_msg = AsyncMock()
        admin_msg.from_user = MagicMock(id=123456)
        admin_msg.answer = AsyncMock()

        snapshot = dict(_RADAR_STATS)
        try:
            _RADAR_STATS["started_at"] = datetime.now(timezone.utc) - timedelta(hours=1, minutes=5)
            _RADAR_STATS["last_run_at"] = datetime.now(timezone.utc)
            _RADAR_STATS["cycles"] = 7
            _RADAR_STATS["seen_count"] = 42
            _RADAR_STATS["sources"] = {
                "kwork": {"raw": 10, "passed": 4, "count": 4, "status": "OK"},
                "tg": {"raw": 8, "passed": 2, "count": 2, "status": "OK"},
                "reddit": {"raw": 0, "passed": 0, "count": 0, "status": "HTTP 429"},
            }

            with patch("src.bot.settings.ADMIN_USER_ID", 123456):
                await handle_status(non_admin_msg)
                non_admin_msg.answer.assert_not_called()

                await handle_status(admin_msg)
                admin_msg.answer.assert_awaited_once()
                text = admin_msg.answer.call_args[0][0]
                assert "7" in text
                assert "42" in text
                assert "Kwork" in text and "OK" in text and "raw: 10 → passed: 4" in text
                assert "TG" in text and "raw: 8 → passed: 2" in text
                assert "Reddit" in text and "HTTP 429" in text and "raw: 0 → passed: 0" in text
        finally:
            _RADAR_STATS.clear()
            _RADAR_STATS.update(snapshot)

    asyncio.run(_test())


def test_security_non_admin_blocked_and_exact_payloads():
    """Verify non-admins are silently ignored on all admin/test commands and tampered payloads are rejected."""
    import asyncio
    from src.bot import handle_status, get_expected_price

    async def _test():
        non_admin = AsyncMock()
        non_admin.from_user = MagicMock(id=777777)
        non_admin.answer = AsyncMock()
        non_admin.answer_invoice = AsyncMock()

        with patch("src.bot.settings.ADMIN_USER_ID", 123456), \
             patch("src.bot.settings.ENABLE_TEST_INVOICE", True):
            await handle_status(non_admin)
            await handle_test_invoice(non_admin)

        non_admin.answer.assert_not_called()
        non_admin.answer_invoice.assert_not_called()

        # Tampered substring payloads must be rejected
        assert get_expected_price("sub_vip_30d") == settings.STARS_PRICE_SUB
        assert get_expected_price("export_csv_leads") == settings.STARS_PRICE_CSV
        assert get_expected_price("sub_hacked") is None
        assert get_expected_price("csv_hacked") is None
        assert get_expected_price("") is None

    asyncio.run(_test())


def test_lifespan_sets_webhook_with_normalized_url_and_secret():
    """Verify lifespan calls bot.set_webhook with clean /webhook URL and WEBHOOK_SECRET."""
    from src.bot import _build_webhook_url

    assert _build_webhook_url("https://lead-radar.onrender.com") == "https://lead-radar.onrender.com/webhook"
    assert _build_webhook_url("https://lead-radar.onrender.com/") == "https://lead-radar.onrender.com/webhook"
    assert _build_webhook_url("https://lead-radar.onrender.com/webhook") == "https://lead-radar.onrender.com/webhook"
    assert _build_webhook_url("https://lead-radar.onrender.com/webhook/") == "https://lead-radar.onrender.com/webhook"
    assert _build_webhook_url("") == ""

    set_webhook_mock = AsyncMock(return_value=True)
    with patch("src.bot.settings.BOT_TOKEN", "123456:TEST_TOKEN"), \
         patch("src.bot.settings.ENABLE_BACKGROUND_RADAR", False), \
         patch("src.bot.settings.WEBHOOK_URL", "https://lead-radar.onrender.com/"), \
         patch("src.bot.settings.WEBHOOK_SECRET", "fresh_render_secret"), \
         patch("src.bot.bot.set_webhook", new=set_webhook_mock):
        with TestClient(app) as tc:
            resp = tc.get("/health")
            assert resp.status_code == 200

    set_webhook_mock.assert_awaited_once_with(
        url="https://lead-radar.onrender.com/webhook",
        secret_token="fresh_render_secret",
    )


def test_webhook_e2e_start_and_vip_channel(client):
    """End-to-end test: POST /webhook with real Telegram JSON updates for /start vip_channel and /start."""
    from aiogram.methods import SendMessage

    captured_methods = []

    async def fake_make_request(bot_inst, method, timeout=None):
        captured_methods.append(method)
        return MagicMock()

    vip_update = {
        "update_id": 900001,
        "message": {
            "message_id": 10,
            "date": 1733400000,
            "chat": {"id": 555111, "type": "private", "first_name": "Иван"},
            "from": {
                "id": 555111,
                "is_bot": False,
                "first_name": "Иван",
                "username": "ivan_dev",
                "language_code": "ru",
            },
            "text": "/start vip_channel",
            "entities": [{"offset": 0, "length": 6, "type": "bot_command"}],
        },
    }

    plain_start_update = {
        "update_id": 900002,
        "message": {
            "message_id": 11,
            "date": 1733400005,
            "chat": {"id": 555111, "type": "private", "first_name": "Иван"},
            "from": {
                "id": 555111,
                "is_bot": False,
                "first_name": "Иван",
                "username": "ivan_dev",
                "language_code": "ru",
            },
            "text": "/start",
            "entities": [{"offset": 0, "length": 6, "type": "bot_command"}],
        },
    }

    with patch("src.bot.bot.session.make_request", new=AsyncMock(side_effect=fake_make_request)), \
         patch("src.bot.logger.exception") as mock_log_exc:
        resp_vip = client.post(
            "/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": settings.WEBHOOK_SECRET},
            json=vip_update,
        )
        assert resp_vip.status_code == 200
        mock_log_exc.assert_not_called()

        resp_plain = client.post(
            "/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": settings.WEBHOOK_SECRET},
            json=plain_start_update,
        )
        assert resp_plain.status_code == 200
        mock_log_exc.assert_not_called()

    assert len(captured_methods) == 2

    vip_method = captured_methods[0]
    assert isinstance(vip_method, SendMessage)
    assert vip_method.chat_id == 555111
    assert vip_method.parse_mode == "HTML"
    assert "VIP-доступ Lead Radar" in vip_method.text
    assert f"{settings.STARS_PRICE_SUB} Stars" in vip_method.text
    vip_buttons = [btn for row in vip_method.reply_markup.inline_keyboard for btn in row]
    assert any(btn.callback_data == "buy_sub" and "Stars" in btn.text for btn in vip_buttons)
    assert any(btn.callback_data == "main_menu" for btn in vip_buttons)

    plain_method = captured_methods[1]
    assert isinstance(plain_method, SendMessage)
    assert plain_method.chat_id == 555111
    assert "Привет, Иван!" in plain_method.text
    plain_callbacks = [btn.callback_data for row in plain_method.reply_markup.inline_keyboard for btn in row]
    assert "buy_sub" in plain_callbacks
    assert "buy_csv" in plain_callbacks


def test_reddit_arctic_shift_oauth_fallback_and_telemetry(tmp_path, monkeypatch):
    """Verify Arctic Shift API, OAuth2 + 401 refresh, stop-words, card meta, and honest _RADAR_STATS telemetry."""
    import asyncio
    import httpx
    from src.bot import _RADAR_STATS, handle_status, run_fl_radar_cycle
    from src.publisher import build_radar_vip_text
    from src.scraper import _REDDIT_OAUTH_CACHE, fetch_reddit_freelance

    arctic_forhire = {
        "data": [
            {
                "id": "r1",
                "subreddit": "forhire",
                "author": "alice_dev",
                "title": "[Hiring] Build Telegram bot with aiogram & FastAPI",
                "selftext": "Budget 250 EUR. Need webhook integration.",
                "permalink": "/r/forhire/comments/r1/tg_bot/",
                "created_utc": 1733640000,
            },
            {
                "id": "r2",
                "subreddit": "forhire",
                "author": "spammer",
                "title": "[For Hire] Python developer looking for work",
                "selftext": "Hire me for python bots",
                "permalink": "/r/forhire/comments/r2/for_hire/",
                "created_utc": 1733640000,
            },
            {
                "id": "r3",
                "subreddit": "forhire",
                "author": "designer_req",
                "title": "[Task] need logo for Python startup",
                "selftext": "Need a minimalist logo",
                "permalink": "/r/forhire/comments/r3/logo/",
                "created_utc": 1733640000,
            },
        ]
    }

    async def _test():
        # 1. Arctic Shift partial resilience: slavelabour returns 500, forhire returns 200 -> OK (Mirror)
        async def _mock_get_mirror(url, **kwargs):
            if "subreddit=slavelabour" in url:
                return MagicMock(status_code=500, headers={}, json=lambda: {})
            return MagicMock(status_code=200, headers={}, json=lambda: arctic_forhire)

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=_mock_get_mirror)
        stats_mirror = {}
        leads = await fetch_reddit_freelance(client, subreddits=["forhire", "slavelabour"], stats_out=stats_mirror)
        assert len(leads) == 1
        lead = leads[0]
        assert lead["company"] == "r/forhire"
        assert lead["author"] == "u/alice_dev"
        assert lead["budget"] == "250 EUR"
        assert lead["url"] == "https://www.reddit.com/r/forhire/comments/r1/tg_bot/"
        assert stats_mirror == {"status": "OK (Mirror)", "raw": 3, "passed": 1, "count": 1}

        vip_card = build_radar_vip_text(lead)
        assert "r/forhire" in vip_card
        assert "u/alice_dev" in vip_card
        assert "250 EUR" in vip_card

        # 2. OAuth2 with 401 token refresh -> OK (OAuth)
        _REDDIT_OAUTH_CACHE["token"] = "stale_token"
        _REDDIT_OAUTH_CACHE["expires_at"] = 9999999999.0
        oauth_payload = {
            "data": {
                "children": [
                    {
                        "kind": "t3",
                        "data": {
                            "id": "o1",
                            "subreddit": "PythonJobs",
                            "author": "bob_cto",
                            "title": "Need a Python scraper using Playwright",
                            "selftext": "Pay $400 USD",
                            "permalink": "/r/PythonJobs/comments/o1/scraper/",
                            "created_utc": 1733640000,
                        },
                    }
                ]
            }
        }
        oauth_calls = {"get": 0, "post": 0}

        async def _mock_post_token(url, **kwargs):
            oauth_calls["post"] += 1
            return MagicMock(status_code=200, json=lambda: {"access_token": "fresh_token", "expires_in": 3600})

        async def _mock_get_oauth(url, **kwargs):
            oauth_calls["get"] += 1
            if oauth_calls["get"] == 1:
                return MagicMock(status_code=401, headers={})
            return MagicMock(status_code=200, headers={}, json=lambda: oauth_payload)

        oauth_client = AsyncMock(spec=httpx.AsyncClient)
        oauth_client.post = AsyncMock(side_effect=_mock_post_token)
        oauth_client.get = AsyncMock(side_effect=_mock_get_oauth)
        stats_oauth = {}
        with patch("src.scraper.settings.REDDIT_CLIENT_ID", "cid"), \
             patch("src.scraper.settings.REDDIT_CLIENT_SECRET", "csec"):
            oauth_leads = await fetch_reddit_freelance(oauth_client, subreddits=["PythonJobs"], stats_out=stats_oauth)
        assert len(oauth_leads) == 1
        assert oauth_leads[0]["author"] == "u/bob_cto"
        assert oauth_calls["post"] == 1 and oauth_calls["get"] == 2
        assert stats_oauth == {"status": "OK (OAuth)", "raw": 1, "passed": 1, "count": 1}

        # 3. Honest error telemetry in _RADAR_STATS and /status (HTTP 403)
        test_sent_file = tmp_path / "sent_hashes_telemetry.json"
        monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)
        snapshot = dict(_RADAR_STATS)
        try:
            async def _fake_kwork(c, stats_out=None):
                if stats_out is not None:
                    stats_out.update({"status": "OK", "raw": 5, "passed": 1, "count": 1})
                return []

            async def _fake_tg(c, stats_out=None):
                if stats_out is not None:
                    stats_out.update({"status": "OK", "raw": 12, "passed": 0, "count": 0})
                return []

            async def _fake_reddit(c, stats_out=None):
                if stats_out is not None:
                    stats_out.update({"status": "HTTP 403", "raw": 0, "passed": 0, "count": 0})
                return []

            with patch("src.bot.fetch_kwork", side_effect=_fake_kwork), \
                 patch("src.bot.fetch_telegram_public_channels", side_effect=_fake_tg), \
                 patch("src.bot.fetch_reddit_freelance", side_effect=_fake_reddit):
                await run_fl_radar_cycle(seen_ids=set(), silent=True)

            assert _RADAR_STATS["sources"]["kwork"]["raw"] == 5
            assert _RADAR_STATS["sources"]["tg"]["raw"] == 12
            assert _RADAR_STATS["sources"]["reddit"]["status"] == "HTTP 403"

            admin_msg = AsyncMock()
            admin_msg.from_user = MagicMock(id=123456)
            admin_msg.answer = AsyncMock()
            with patch("src.bot.settings.ADMIN_USER_ID", 123456):
                await handle_status(admin_msg)
            status_text = admin_msg.answer.call_args[0][0]
            assert "Kwork: <b>OK</b> (raw: 5 → passed: 1)" in status_text
            assert "TG: <b>OK</b> (raw: 12 → passed: 0)" in status_text
            assert "Reddit: <b>HTTP 403</b> (raw: 0 → passed: 0)" in status_text
        finally:
            _RADAR_STATS.clear()
            _RADAR_STATS.update(snapshot)

    asyncio.run(_test())


def test_reddit_vip_escaping_delivery_telemetry_and_peek_command(tmp_path, monkeypatch):
    """Verify HTML escaping in build_radar_vip_text, delivery telemetry in /status, and /peek_reddit."""
    import asyncio
    from src.bot import _RADAR_STATS, handle_peek_reddit, handle_status, run_fl_radar_cycle
    from src.publisher import build_radar_vip_text

    # 1. HTML escaping for <script>, &, [Hiring], author, subreddit, budget
    tricky_lead = {
        "title": "[Hiring] Build bot <script>alert(1)</script> & API > 2",
        "company": "r/forhire&test",
        "author": "u/dev_<x>&y",
        "budget": "$300 < $500 & up",
        "source": "reddit_freelance",
        "url": "https://www.reddit.com/r/forhire/comments/xyz/test/",
        "raw_content": "Need <script>bad()</script> FastAPI & Playwright >= 1.40",
    }
    card = build_radar_vip_text(tricky_lead)
    assert "<script>" not in card
    assert "&lt;script&gt;" not in card or "FastAPI &amp; Playwright" in card
    assert "[Hiring] Build bot" in card
    assert "&amp; API &gt; 2" in card
    assert "r/forhire&amp;test" in card
    assert "u/dev_&lt;x&gt;&amp;y" in card
    assert "$300 &lt; $500 &amp; up" in card

    async def _test():
        test_sent_file = tmp_path / "sent_hashes_delivery.json"
        monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)
        snapshot = dict(_RADAR_STATS)
        try:
            _RADAR_STATS["vip_sent"] = 0
            _RADAR_STATS["skipped_seen"] = 0
            _RADAR_STATS["last_publish_error"] = None

            lead_new = {
                "title": "[Hiring] Python Telegram bot",
                "company": "r/forhire",
                "author": "u/client1",
                "url": "https://www.reddit.com/r/forhire/comments/n1/bot/",
                "url_hash": compute_url_hash("https://www.reddit.com/r/forhire/comments/n1/bot/"),
                "stack": "python",
                "budget": "$200",
                "source": "reddit_freelance",
                "raw_content": "Build aiogram bot",
                "is_vibecode_gig": 1,
                "posted": 1,
            }
            lead_seen = {
                "title": "[Hiring] Already seen bot",
                "company": "r/forhire",
                "author": "u/client2",
                "url": "https://www.reddit.com/r/forhire/comments/s1/seen/",
                "url_hash": compute_url_hash("https://www.reddit.com/r/forhire/comments/s1/seen/"),
                "stack": "python",
                "budget": "$100",
                "source": "reddit_freelance",
                "raw_content": "Old post",
                "is_vibecode_gig": 1,
                "posted": 1,
            }

            seen_ids = {lead_seen["url_hash"]}

            # 2a. Failed VIP send records last_publish_error without incrementing vip_sent
            from src.fl_ai import FreelanceAIResult
            _ok_ai = FreelanceAIResult(
                is_junk=False,
                ai_solvable=True,
                ai_verdict="Закрывается с ИИ",
                summary_ru="Build aiogram bot",
                used_llm=True,
            )
            fail_bot = AsyncMock()
            fail_bot.send_message = AsyncMock(side_effect=RuntimeError("Chat not found <bad>"))
            with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[]), \
                 patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
                 patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[lead_new, lead_seen]), \
                 patch("src.bot.analyze_freelance_lead", new_callable=AsyncMock, return_value=_ok_ai), \
                 patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
                 patch("src.bot.settings.PUBLIC_CHANNEL_ID", ""), \
                 patch("src.bot.asyncio.sleep", new=AsyncMock()):
                sent = await run_fl_radar_cycle(seen_ids=seen_ids, silent=False, bot_instance=fail_bot)
            assert sent == 0
            assert _RADAR_STATS["vip_sent"] == 0
            assert _RADAR_STATS["skipped_seen"] == 1
            assert "Chat not found" in (_RADAR_STATS["last_publish_error"] or "")

            # 2b. Successful VIP send increments vip_sent
            ok_bot = AsyncMock()
            ok_bot.send_message = AsyncMock()
            with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[]), \
                 patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
                 patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[lead_new, lead_seen]), \
                 patch("src.bot.analyze_freelance_lead", new_callable=AsyncMock, return_value=_ok_ai), \
                 patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
                 patch("src.bot.settings.PUBLIC_CHANNEL_ID", ""), \
                 patch("src.bot.asyncio.sleep", new=AsyncMock()):
                sent_ok = await run_fl_radar_cycle(seen_ids=seen_ids, silent=False, bot_instance=ok_bot)
            assert sent_ok == 1
            assert _RADAR_STATS["vip_sent"] == 1
            assert _RADAR_STATS["skipped_seen"] == 2

            admin_msg = AsyncMock()
            admin_msg.from_user = MagicMock(id=123456)
            admin_msg.answer = AsyncMock()
            with patch("src.bot.settings.ADMIN_USER_ID", 123456):
                await handle_status(admin_msg)
            st_text = admin_msg.answer.call_args[0][0]
            assert "Отправлено в VIP:</b> 1" in st_text
            assert "Пропущено (seen):</b> 2" in st_text
            assert "Chat not found &lt;bad&gt;" in st_text

            # 3. /peek_reddit sends up to 3 cards to admin without modifying seen_ids
            non_admin = AsyncMock()
            non_admin.from_user = MagicMock(id=999999)
            non_admin.answer = AsyncMock()

            peek_admin = AsyncMock()
            peek_admin.from_user = MagicMock(id=123456)
            peek_admin.answer = AsyncMock()
            sample_leads = [dict(lead_new, title=f"[Hiring] Python task {i}") for i in range(4)]

            async def _fake_peek_fetch(c, stats_out=None):
                if stats_out is not None:
                    stats_out.update({"status": "OK (Mirror)", "raw": 10, "passed": 4})
                return sample_leads

            seen_before = set(seen_ids)
            with patch("src.bot.settings.ADMIN_USER_ID", 123456), \
                 patch("src.bot.fetch_reddit_freelance", side_effect=_fake_peek_fetch):
                await handle_peek_reddit(non_admin)
                non_admin.answer.assert_not_called()
                await handle_peek_reddit(peek_admin)

            assert peek_admin.answer.await_count == 4  # 1 summary + 3 cards
            assert seen_ids == seen_before
        finally:
            _RADAR_STATS.clear()
            _RADAR_STATS.update(snapshot)

    asyncio.run(_test())
