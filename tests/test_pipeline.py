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
    fetch_fl_ru,
    enrich_fl_ru_lead,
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

    # Default synthetic budgets must NOT trigger corporate exclusion
    default_python_budget = DEFAULT_BUDGETS["python"]
    assert is_vibecode_gig("Need a Telegram bot developer for crypto project", budget=default_python_budget)
    assert is_vibecode_gig("Python script for web scraping and data extraction", budget=DEFAULT_BUDGETS["ai"])
    assert is_vibecode_gig("Real estate scraper tool", budget="$95,000 - $150,000 / yr ($60 - $100 / hr)")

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
        msg_regular.answer.assert_called_once_with("⛔ Тестовые инвойсы отключены в продакшене.")
        assert not msg_regular.answer_invoice.called

        # Case 2: Enabled via setting (testing mode)
        settings.ENABLE_TEST_INVOICE = True

        # Non-admin rejected
        msg_unauth = AsyncMock()
        msg_unauth.from_user.id = 11111
        await handle_test_invoice(msg_unauth)
        msg_unauth.answer.assert_called_once_with("⛔ Команда доступна только администратору.")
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
    assert is_vibecode_gig("Разработать Telegram бота на Python", source="fl_ru")
    assert is_vibecode_gig("Сделать парсинг маркетплейсов", text="Через API и FastAPI", source="fl_ru")
    assert is_vibecode_gig("Автоматизация воронки с ИИ", text="Интеграция нейросети и вебхуков", source="habr_freelance")
    assert is_vibecode_gig("Быстрый MVP лендинг", source="weblancer")
    assert not is_vibecode_gig("Дизайн визитки в CorelDraw", text="Нужен макет для печати", source="fl_ru")
    assert not is_vibecode_gig("Водитель на доставку", text="Развоз по городу", source="fl_ru")
    assert not is_vibecode_gig("Работа с документами", text="Для компании и продвижении", source="fl_ru")
    assert not is_vibecode_gig("Снять видео для рекламы бота", source="fl_ru")
    assert not is_vibecode_gig("Настроить таргет для AI сервиса", source="kwork")
    assert not is_vibecode_gig("Обзвон клиентов по базе", text="Нужен скрипт", source="fl_ru")


def test_ru_pitch_template_and_routing_isolation(tmp_path, monkeypatch):
    import asyncio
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

        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>FL.ru</title>
          <item>
            <title>Нужен Telegram бот для заявок (Бюджет: 25 000 &#8381;, для всех)</title>
            <link>https://www.fl.ru/projects/999001/bot.html</link>
            <description>Требуется бот на Python и FastAPI с вебхуком.</description>
          </item>
          <item>
            <title>Парсер товаров с сайта (для всех)</title>
            <link>https://www.fl.ru/projects/999002/parser.html</link>
            <description>Сбор каталога в CSV.</description>
          </item>
          <item>
            <title>Нарисовать логотип кофейни (Бюджет: 3 000 &#8381;, для всех)</title>
            <link>https://www.fl.ru/projects/999003/logo.html</link>
            <description>Векторная графика.</description>
          </item>
        </channel></rss>"""

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = rss_xml
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_resp)

        fl_leads = await fetch_fl_ru(mock_client)
        assert len(fl_leads) == 2
        assert fl_leads[0]["title"] == "Нужен Telegram бот для заявок"
        assert fl_leads[0]["budget"] == "25 000 ₽"
        assert fl_leads[0]["source"] == "fl_ru"
        assert fl_leads[0]["is_vibecode_gig"] == 1
        assert fl_leads[1]["budget"] == "Договорная"
        assert "/ yr" not in fl_leads[1]["budget"]

        # Verify compact RU alert text (no pitch template)
        pitch = build_vibecode_pitch_text(fl_leads[0])
        assert "<b>Нужен Telegram бот для заявок</b>" in pitch
        assert "25 000 ₽" in pitch
        assert "fl_ru" in pitch
        assert "Шаблон отклика" not in pitch
        assert "Здравствуйте! Увидел вашу задачу" not in pitch

        # Save to DB and verify strict isolation from public/VIP and SEO site
        await save_leads_to_db(fl_leads)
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
                    "FL.ru Заказчик",
                    "https://www.fl.ru/projects/999111/parser.html",
                    "hash_fl_parser",
                    "python",
                    "15 000 ₽",
                    "fl_ru",
                    "Парсер каталога",
                ),
            )
            await conn.commit()
        finally:
            await conn.close()

        with patch("src.scraper.fetch_fl_ru", new_callable=AsyncMock, return_value=[]), \
             patch("src.scraper.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]):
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
        assert not is_vibecode_gig(bad_title, source="fl_ru"), f"Should exclude: {bad_title}"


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


def test_enrich_fl_ru_lead_and_filtering():
    import asyncio
    import httpx

    async def _test():
        long_desc = "Нужен Python разработчик для создания Telegram-бота с интеграцией Stripe и FastAPI. " * 10
        sample_html = f"""
        <html><body>
          <div itemtype="https://schema.org/BreadcrumbList">
            <span itemprop="name">Все проекты</span>
            <span itemprop="name">Программирование</span>
            <span itemprop="name">Веб-программирование</span>
          </div>
          <div>Откликнулись: 4</div>
          <span>Для всех</span>
          <div id="projectp5530995" class="text-5 fl-project-content__description-text">{long_desc}</div>
        </body></html>
        """

        base_lead = {
            "title": "Telegram бот на Python",
            "url": "https://www.fl.ru/projects/5530995/bot.html",
            "raw_content": "Короткое RSS описание",
            "budget": "15 000 ₽",
            "source": "fl_ru",
        }

        mock_ok = MagicMock(status_code=200, text=sample_html)
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get = AsyncMock(return_value=mock_ok)

        enriched = await enrich_fl_ru_lead(mock_client, base_lead)
        assert enriched["replies_count"] == 4
        assert enriched["is_closed"] is False
        assert enriched["is_for_all"] is True
        assert enriched["category"] == "Программирование / Веб-программирование"
        assert len(enriched["raw_content"]) == 450

        # Soft fallback on 403
        mock_403 = MagicMock(status_code=403, text="Forbidden")
        mock_client.get = AsyncMock(return_value=mock_403)
        fallback = await enrich_fl_ru_lead(mock_client, base_lead)
        assert fallback["raw_content"] == "Короткое RSS описание"
        assert fallback.get("replies_count") is None

        # Admin card formatting: status line + 400-char preview
        pitch = build_vibecode_pitch_text(enriched)
        assert "Откликов: 4 · Для всех" in pitch
        assert len(enriched["raw_content"]) == 450
        assert "..." in pitch

        enriched_paid = dict(enriched, is_for_all=False, replies_count=7)
        assert "Откликов: 7 · Платный" in build_vibecode_pitch_text(enriched_paid)

        # Filtering in fetch_fl_ru: closed, >= 15 replies, excluded category
        rss_xml = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0"><channel>
          <item><title>Telegram бот 1</title><link>https://www.fl.ru/projects/1/a.html</link><description>Python бот</description></item>
          <item><title>Telegram бот 2 (закрыт)</title><link>https://www.fl.ru/projects/2/b.html</link><description>Python бот</description></item>
          <item><title>Telegram бот 3 (много откликов)</title><link>https://www.fl.ru/projects/3/c.html</link><description>Python бот</description></item>
          <item><title>Сайт на WordPress и бот</title><link>https://www.fl.ru/projects/4/d.html</link><description>Python бот</description></item>
        </channel></rss>"""

        pages = {
            "https://www.fl.ru/rss/all.xml": MagicMock(status_code=200, text=rss_xml),
            "https://www.fl.ru/projects/1/a.html": MagicMock(
                status_code=200,
                text='<div itemtype="https://schema.org/BreadcrumbList"><span itemprop="name">Программирование</span></div><div>Откликнулся: 1</div>',
            ),
            "https://www.fl.ru/projects/2/b.html": MagicMock(
                status_code=200,
                text="<div>Заказ находится в архиве</div><div>Откликнулись: 2</div>",
            ),
            "https://www.fl.ru/projects/3/c.html": MagicMock(
                status_code=200,
                text="<div>Откликнулись: 15</div>",
            ),
            "https://www.fl.ru/projects/4/d.html": MagicMock(
                status_code=200,
                text='<div itemtype="https://schema.org/BreadcrumbList"><span itemprop="name">WordPress</span></div><div>Откликнулись: 3</div>',
            ),
        }

        async def _route_get(url, **kwargs):
            return pages[url]

        mock_client.get = AsyncMock(side_effect=_route_get)
        filtered = await fetch_fl_ru(mock_client)
        assert len(filtered) == 1
        assert filtered[0]["url"] == "https://www.fl.ru/projects/1/a.html"
        assert filtered[0]["replies_count"] == 1

    asyncio.run(_test())
