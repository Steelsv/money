from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from src.bot import run_fl_radar_cycle
from src.config import settings
from src.fl_ai import (
    FL_AI_STATS,
    FreelanceAIResult,
    analyze_freelance_lead,
    is_obvious_fl_junk,
)
from src.publisher import build_radar_vip_keyboard, build_radar_vip_text
from src.scraper import compute_url_hash
from src.ui_icons import ICONS, btn, ico
from src.vacancies.antifraud import FL_LLM_DAILY_QUOTA, LLM_DAILY_QUOTA
from src.vacancies.router import (
    VacAdminPanelCB,
    _ADMIN_PENDING_INPUT,
    handle_admin_panel,
    handle_admin_panel_callback,
    handle_admin_pending_input,
)
from src.vacancies.storage import InMemoryVacancyStorage, set_vacancy_storage


def _make_user(uid: int, username: str | None = None, full_name: str = "User"):
    return SimpleNamespace(
        id=uid,
        username=username,
        full_name=full_name,
        first_name=full_name.split()[0],
        last_name=None,
    )


def _make_message(user, text: str = "", bot=None):
    return SimpleNamespace(
        from_user=user,
        text=text,
        bot=bot or SimpleNamespace(send_message=AsyncMock()),
        answer=AsyncMock(),
        edit_text=AsyncMock(),
    )


def _make_callback(user, bot=None):
    return SimpleNamespace(
        from_user=user,
        bot=bot or SimpleNamespace(send_message=AsyncMock()),
        message=SimpleNamespace(
            text="panel",
            html_text="panel",
            edit_text=AsyncMock(),
            edit_reply_markup=AsyncMock(),
            answer=AsyncMock(),
        ),
        answer=AsyncMock(),
    )


def test_is_obvious_fl_junk_blocks_verification_and_microtasks():
    assert is_obvious_fl_junk(
        "[HIRING] 5 min task, paying 10 bucks / verify my Google account",
        "Need quick SMS phone verification",
        "$10",
    ) is True
    assert is_obvious_fl_junk(
        "Help me verify my Google Account for Antigravity - $6",
        "Quick verification needed, paying 6 bucks",
        "$6",
    ) is True
    assert is_obvious_fl_junk(
        "[HIRING] Need Python Telegram bot for parsing ($150)",
        "Looking for developer to build aiogram + playwright scraper",
        "$150",
    ) is False
    assert is_obvious_fl_junk(
        "Нужен парсер и Telegram-бот на Python",
        "Бюджет 15 000 ₽, срок 3 дня",
        "15 000 ₽",
    ) is False


def test_analyze_freelance_lead_groq_json_quota_and_fallback(monkeypatch):
    async def _run():
        FL_LLM_DAILY_QUOTA.reset()
        LLM_DAILY_QUOTA.reset()
        stats_snap = dict(FL_AI_STATS)
        for k in FL_AI_STATS:
            FL_AI_STATS[k] = 0

        try:
            monkeypatch.setattr(settings, "LLM_API_KEY", "test_key_123")
            monkeypatch.setattr(settings, "LLM_BASE_URL", "https://api.groq.com/openai/v1")
            monkeypatch.setattr(settings, "LLM_MODEL", "openai/gpt-oss-120b")
            monkeypatch.setattr(settings, "FL_LLM_MODEL", "openai/gpt-oss-20b")
            monkeypatch.setattr(settings, "LLM_MAX_CALLS_PER_DAY", 95)

            # 1. Pre-filter junk: zero HTTP calls, zero quota consumed
            called = {"count": 0}

            def _handler_ok(req: httpx.Request) -> httpx.Response:
                called["count"] += 1
                body = json.loads(req.content.decode("utf-8"))
                assert body["max_tokens"] == 1200
                assert body["model"] == "openai/gpt-oss-20b"
                payload = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "is_junk": False,
                                        "ai_solvable": True,
                                        "ai_verdict": "Закрывается с ИИ · скрипт/бот",
                                        "summary_ru": "Нужен Telegram-бот на Python для парсинга каталога. На выходе рабочий скрипт с выгрузкой в CSV. Бюджет $150.",
                                    },
                                    ensure_ascii=False,
                                )
                            },
                        }
                    ]
                }
                return httpx.Response(200, json=payload)

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_ok)) as client:
                junk_res = await analyze_freelance_lead(
                    title="Help me verify my Google Account for Antigravity - $6",
                    body="Quick verify",
                    source="reddit_freelance",
                    budget="$6",
                    client=client,
                )
                assert junk_res.is_junk is True
                assert junk_res.used_llm is False
                assert called["count"] == 0
                assert FL_LLM_DAILY_QUOTA.current_count() == 0

                # 2. Valid Groq HTTP 200 -> parses JSON and consumes FL quota only
                good_res = await analyze_freelance_lead(
                    title="[HIRING] Need Python Telegram bot for parsing ($150)",
                    body="Build aiogram bot + scraper, export to CSV.",
                    source="reddit_freelance",
                    budget="$150",
                    client=client,
                )
                assert good_res.is_junk is False
                assert good_res.ai_solvable is True
                assert good_res.used_llm is True
                assert "Закрывается с ИИ" in good_res.ai_verdict
                assert "Telegram-бот" in good_res.summary_ru
                assert called["count"] == 1
                assert FL_LLM_DAILY_QUOTA.current_count() == 1
                assert LLM_DAILY_QUOTA.current_count() == 0

            # 3. HTTP 500 -> graceful fallback, quota NOT consumed
            def _handler_500(req: httpx.Request) -> httpx.Response:
                return httpx.Response(500, text="Internal Server Error")

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_500)) as client_err:
                fb_500 = await analyze_freelance_lead(
                    title="[HIRING] FastAPI webhook backend",
                    body="Need simple FastAPI webhook service for Stripe events.",
                    source="reddit_freelance",
                    budget="$200",
                    client=client_err,
                )
                assert fb_500.is_junk is False
                assert fb_500.used_llm is False
                assert "FastAPI webhook" in fb_500.summary_ru
                assert FL_LLM_DAILY_QUOTA.current_count() == 1

            # 4. Missing API key -> graceful fallback, quota NOT consumed
            monkeypatch.setattr(settings, "LLM_API_KEY", "")
            fb_nokey = await analyze_freelance_lead(
                title="Скрипт автоматизации таблиц",
                body="Нужен Python-скрипт для обработки Excel отчётов.",
                source="kwork",
                budget="12000 ₽",
            )
            assert fb_nokey.is_junk is False
            assert fb_nokey.used_llm is False
            assert "Python-скрипт" in fb_nokey.summary_ru
            assert FL_LLM_DAILY_QUOTA.current_count() == 1
        finally:
            FL_LLM_DAILY_QUOTA.reset()
            LLM_DAILY_QUOTA.reset()
            FL_AI_STATS.clear()
            FL_AI_STATS.update(stats_snap)

    asyncio.run(_run())


def test_ui_icons_monochrome_default_and_smart_vip_card(monkeypatch):
    # Default config is False (no Premium)
    monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", False)

    for role in ("bell", "money", "grad", "link", "settings", "stats", "play", "ban", "back"):
        sym = ico(role)
        assert "<tg-emoji" not in sym
        assert sym == ICONS[role][1]
        assert sym

    button = btn("Открыть заказ", icon_key="link", url="https://example.com/order/1")
    assert button.icon_custom_emoji_id is None
    assert button.text == f"{ICONS['link'][1]} Открыть заказ"

    # No duplicate prefix when text already starts with fallback '+'
    plus_btn = btn("+ Добавить @username", icon_key="plus", callback_data="x")
    assert plus_btn.icon_custom_emoji_id is None
    assert plus_btn.text == "+ Добавить @username"

    # Smart VIP card formatting with HTML escaping
    lead = {
        "title": "[HIRING] Bot <script>alert(1)</script> & Parser",
        "budget": "$150",
        "source": "reddit_freelance",
        "url": "https://www.reddit.com/r/forhire/comments/abc/bot/",
        "raw_content": "Build aiogram bot",
    }
    ai_res = FreelanceAIResult(
        is_junk=False,
        ai_solvable=True,
        ai_verdict="Закрывается с ИИ · скрипт/бот",
        summary_ru="Нужен Telegram-бот <test> для парсинга & выгрузки.",
        used_llm=True,
    )
    text = build_radar_vip_text(lead, ai_result=ai_res)
    assert f"{ico('bell')} <b>Новый заказ · Reddit</b>" in text
    assert f"{ico('money')} Бюджет: <b>$150</b>" in text
    assert f"{ico('grad')} Закрывается с ИИ · скрипт/бот" in text
    assert "<blockquote>Нужен Telegram-бот &lt;test&gt; для парсинга &amp; выгрузки.</blockquote>" in text
    assert "<script>" not in text

    kb = build_radar_vip_keyboard(lead["url"], use_ui_icons=True)
    assert kb is not None
    kb_btn = kb.inline_keyboard[0][0]
    assert kb_btn.icon_custom_emoji_id is None
    assert kb_btn.text == f"{ICONS['link'][1]} Открыть заказ"


def test_fl_radar_cycle_skips_junk_and_persists_seen(tmp_path, monkeypatch):
    test_sent_file = tmp_path / "sent_hashes_junk.json"
    monkeypatch.setattr("src.publisher.SENT_HASHES_PATH", test_sent_file)
    monkeypatch.setattr(settings, "LLM_API_KEY", "")

    junk_lead = {
        "title": "[HIRING] 5 min task, paying 10 bucks / verify my Google account",
        "url": "https://www.reddit.com/r/slavelabour/comments/j1/verify/",
        "url_hash": compute_url_hash("https://www.reddit.com/r/slavelabour/comments/j1/verify/"),
        "stack": "python",
        "budget": "$10",
        "source": "reddit_freelance",
        "raw_content": "Verify Google account for $10",
    }
    good_lead = {
        "title": "[HIRING] Need Python Telegram bot for parsing ($150)",
        "url": "https://kwork.ru/projects/999001/view",
        "url_hash": compute_url_hash("https://kwork.ru/projects/999001/view"),
        "stack": "python",
        "budget": "$150",
        "source": "kwork",
        "raw_content": "Build aiogram bot and Playwright scraper.",
    }

    async def _run():
        seen_ids = set()
        mock_bot = AsyncMock()
        mock_bot.send_message = AsyncMock()

        with patch("src.bot.fetch_kwork", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_telegram_public_channels", new_callable=AsyncMock, return_value=[]), \
             patch("src.bot.fetch_reddit_freelance", new_callable=AsyncMock, return_value=[junk_lead, good_lead]), \
             patch("src.bot.settings.VIP_CHANNEL_ID", "-100999888777"), \
             patch("src.bot.settings.PUBLIC_CHANNEL_ID", ""), \
             patch("src.bot.asyncio.sleep", new=AsyncMock()):
            sent = await run_fl_radar_cycle(seen_ids=seen_ids, silent=False, bot_instance=mock_bot)

        assert sent == 1
        assert mock_bot.send_message.await_count == 1
        assert junk_lead["url_hash"] in seen_ids
        assert good_lead["url_hash"] in seen_ids
        sent_text = mock_bot.send_message.await_args.kwargs["text"]
        assert "Python Telegram bot" in sent_text
        assert "<blockquote>" in sent_text

    asyncio.run(_run())


def test_v26_kwork_autofill_not_junk_and_no_slavelabour():
    from src.scraper import REDDIT_FREELANCE_SUBREDDITS

    assert is_obvious_fl_junk(
        "Добавить автонаполнение на сайт",
        "Нужно настроить скрипт парсинга новостей и автонаполнение сайта на WordPress/Python.",
        "2 000 ₽",
    ) is False
    assert "slavelabour" not in REDDIT_FREELANCE_SUBREDDITS


def test_admin_panel_strict_acl_and_fl_ai_status_line(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        _ADMIN_PENDING_INPUT.clear()
        monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

        try:
            intruder = _make_user(9999, username="intruder")
            msg_intruder = _make_message(intruder, text="/admin")
            await handle_admin_panel(msg_intruder)
            assert msg_intruder.answer.await_count == 0

            # Every admin panel callback action must reject non-admin with alert
            for action, val in (
                ("main", ""),
                ("status", ""),
                ("run_now", ""),
                ("peek", "tg"),
                ("access", ""),
                ("blocklist", ""),
                ("purge", ""),
                ("ask_whitelist", ""),
                ("ask_ban_company", ""),
                ("ask_ban_word", ""),
                ("revoke_uid", "42"),
            ):
                cb = _make_callback(intruder)
                await handle_admin_panel_callback(cb, VacAdminPanelCB(action=action, value=val))
                assert cb.answer.await_args.kwargs.get("show_alert") is True
                assert cb.message.edit_text.await_count == 0

            # Pending text input handler must also reject non-admin
            _ADMIN_PENDING_INPUT[9999] = {"mode": "add_whitelist"}
            msg_inject = _make_message(intruder, text="@hacked")
            await handle_admin_pending_input(msg_inject)
            assert msg_inject.answer.await_count == 0
            assert await storage.is_preapproved_username("hacked") is False

            # Admin status screen shows Freelance AI telemetry line
            admin = _make_user(1001, username="boss")
            cb_admin = _make_callback(admin)
            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="status"))
            status_text = cb_admin.message.edit_text.await_args.args[0]
            assert "Фриланс ИИ: проверено" in status_text
            assert "отсеяно мусора" in status_text
            assert "с ИИ" in status_text
        finally:
            _ADMIN_PENDING_INPUT.clear()
            set_vacancy_storage(None)

    asyncio.run(_run())


def test_is_obvious_fl_junk_blocks_for_hire_but_keeps_hiring():
    assert is_obvious_fl_junk("[FOR HIRE] Python & Telegram bot developer", "Available for work", "$25/hr") is True
    assert is_obvious_fl_junk("[For Hire] Fullstack dev", "5 years experience", "") is True
    assert is_obvious_fl_junk("[OFFER] I will build your automation script", "Fast delivery", "$30") is True
    assert is_obvious_fl_junk("Senior Python Developer available for work", "DM me", "") is True

    assert is_obvious_fl_junk("[HIRING] Need Python bot developer", "Must be available for work this week", "$200") is False
    assert is_obvious_fl_junk("[TASK] Scrape 500 product pages", "Need clean CSV output", "$60") is False


def test_fetch_reddit_freelance_arctic_shift_422_retry_and_for_hire_filter(monkeypatch):
    from src.scraper import fetch_reddit_freelance

    calls = {"count": 0, "sleeps": []}

    def _handler(request: httpx.Request) -> httpx.Response:
        assert "arctic-shift.photon-reddit.com/api/posts/search" in str(request.url)
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(422, json={"data": None, "error": "Timeout. Maybe slow down a bit"})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "title": "[FOR HIRE] Python automation dev available for work",
                        "selftext": "Hire me for scraping and bots",
                        "subreddit": "DoneDirtCheap",
                        "permalink": "/r/DoneDirtCheap/comments/abc1/for_hire/",
                        "author": "dev1",
                    },
                    {
                        "title": "[HIRING] Need Python Telegram scraper ($100)",
                        "selftext": "Looking for someone to build an aiogram + playwright parser",
                        "subreddit": "DoneDirtCheap",
                        "permalink": "/r/DoneDirtCheap/comments/abc2/hiring/",
                        "author": "client1",
                    },
                ]
            },
        )

    async def _fake_sleep(sec: float) -> None:
        calls["sleeps"].append(sec)

    async def _run():
        monkeypatch.setattr(settings, "REDDIT_CLIENT_ID", "")
        monkeypatch.setattr(settings, "REDDIT_CLIENT_SECRET", "")
        monkeypatch.setattr("src.scraper.asyncio.sleep", _fake_sleep)
        stats: dict = {}
        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            leads = await fetch_reddit_freelance(client, subreddits=["DoneDirtCheap"], stats_out=stats)
        return leads, stats

    leads, stats = asyncio.run(_run())
    assert calls["count"] == 2
    assert calls["sleeps"] == [3.5]
    assert len(leads) == 1
    assert leads[0]["title"].startswith("[HIRING]")
    assert stats["status"] == "OK (Mirror)"


def test_is_obvious_fl_junk_blocks_ads_fulltime_manuscripts_and_passes_ozon():
    # 1. Native TG ads & infobiz (Settly / ИП в Грузии)
    assert is_obvious_fl_junk(
        "Settly — открыть ИП в Грузии под ключ",
        "Поможем подать декларацию и снизить налог с дохода. erid: 2Vtzqwp",
        "",
    ) is True
    assert is_obvious_fl_junk(
        "Бесплатный вебинар по нейросетям #реклама",
        "Используй промокод START и подпишись на канал",
        "",
    ) is True

    # 2. Full-time vacancies (Applied AI Engineer в Revolut + Senior title without order markers)
    assert is_obvious_fl_junk(
        "Applied AI Engineer в Revolut",
        "Full-time, relocation to EU/UK/UAE, оформление в штат",
        "",
    ) is True
    assert is_obvious_fl_junk(
        "Senior Backend Engineer",
        "Ищем разработчика в команду на полную занятость #вакансия",
        "",
    ) is True
    # Senior with explicit freelance order marker must pass pre-filter
    assert is_obvious_fl_junk(
        "Нужен Senior Python разработчик на проект",
        "Разовая задача: сделать парсер каталога, бюджет 25000 ₽",
        "25000 ₽",
    ) is False

    # 3. Literary contests / manuscripts
    assert is_obvious_fl_junk(
        "[Свежая рукопись] Конкурс фантастики",
        "Открыт приём рукописей и синопсисов до конца месяца",
        "",
    ) is True

    # 4. Real AI-freelance order (Ozon cards) must pass pre-filter
    assert is_obvious_fl_junk(
        "[Свежая съёмка] Карточки для Ozon с ИИ",
        "Нужно сделать продающие карточки товара для маркетплейса Ozon с использованием нейросетей",
        "5000 ₽",
    ) is False


def test_tg_lead_fail_closed_on_llm_fallback(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from src.bot import run_fl_radar_cycle

    tg_lead = {
        "title": "Нужен специалист по автоматизации",
        "url": "https://t.me/freelancechoice/9991",
        "url_hash": "hash_tg_fail_1",
        "source": "tg_freelance",
        "budget": "По договорённости",
        "raw_content": "Сделать бота и интеграцию с CRM",
    }
    kwork_lead = {
        "title": "Парсер товаров Kwork",
        "url": "https://kwork.ru/projects/9992",
        "url_hash": "hash_kw_fail_2",
        "source": "kwork",
        "budget": "3000 ₽",
        "raw_content": "Собрать каталог товаров в CSV",
    }

    async def _run(fallback_reason: str):
        seen_ids: set[str] = set()
        sent_messages: list[dict] = []
        scheduled_teasers: list[dict] = []

        async def _fake_tg(client, stats_out=None):
            return [dict(tg_lead)]

        async def _fake_kwork(client, stats_out=None):
            return [dict(kwork_lead)]

        async def _fake_reddit(client, stats_out=None):
            return []

        async def _fake_analyze(title, body, source, budget, client=None):
            return FreelanceAIResult(
                is_junk=False,
                ai_solvable=False,
                ai_verdict="Ручная оценка",
                summary_ru=body[:100],
                used_llm=False,
                fallback_reason=fallback_reason,
            )

        async def _fake_send(bot_inst, label="", error_out=None, **kwargs):
            sent_messages.append({"label": label, **kwargs})
            return True

        def _fake_schedule(**kwargs):
            scheduled_teasers.append(kwargs)

        monkeypatch.setattr("src.bot.init_db", AsyncMock())
        monkeypatch.setattr("src.bot.save_leads_to_db", AsyncMock())
        monkeypatch.setattr("src.bot.save_sent_hashes", MagicMock())
        monkeypatch.setattr("src.bot._sync_fl_seen_hashes_to_db", AsyncMock())
        monkeypatch.setattr("src.bot.fetch_telegram_public_channels", _fake_tg)
        monkeypatch.setattr("src.bot.fetch_kwork", _fake_kwork)
        monkeypatch.setattr("src.bot.fetch_reddit_freelance", _fake_reddit)
        monkeypatch.setattr("src.bot.analyze_freelance_lead", _fake_analyze)
        monkeypatch.setattr("src.bot._send_message_with_retry", _fake_send)
        monkeypatch.setattr("src.bot.schedule_public_teaser", _fake_schedule)
        monkeypatch.setattr(settings, "VIP_CHANNEL_ID", "-100111222333")
        monkeypatch.setattr(settings, "PUBLIC_CHANNEL_ID", "-100444555666")

        sent_count = await run_fl_radar_cycle(seen_ids=seen_ids, silent=False, bot_instance=MagicMock())
        return sent_count, seen_ids, sent_messages, scheduled_teasers

    # Case 1: LLM HTTP error -> TG blocked & marked seen; Kwork still published
    sent_count, seen_ids, sent_msgs, teasers = asyncio.run(_run("http_500"))
    assert sent_count == 1
    assert len(sent_msgs) == 1
    assert "hash_kw_" in sent_msgs[0]["label"]
    assert len(teasers) == 1
    assert teasers[0]["lead"]["url_hash"] == "hash_kw_fail_2"
    assert "hash_tg_fail_1" in seen_ids
    assert "hash_kw_fail_2" in seen_ids

    # Case 2: Quota exhausted -> TG blocked and NOT marked seen (can be retried later)
    import src.bot as _bot_mod
    _bot_mod._SEEN_FL_CONTENT_HASHES.clear()
    sent_count2, seen_ids2, sent_msgs2, _ = asyncio.run(_run("quota_exhausted"))
    assert sent_count2 == 1
    assert len(sent_msgs2) == 1
    assert "hash_tg_fail_1" not in seen_ids2
    assert "hash_kw_fail_2" in seen_ids2


def test_content_hash_ignores_trailing_geo_parens():
    from src.vacancies.models import compute_vacancy_content_hash

    desc = "Проверка и модерация карточек адресов в системе, удалённый формат работы, смены 2/2."
    h_msk = compute_vacancy_content_hash("Яндекс", "Модератор адресных баз (Москва)", desc)
    h_spb = compute_vacancy_content_hash("Яндекс", "Модератор адресных баз (Санкт-Петербург)", desc)
    h_base = compute_vacancy_content_hash("Яндекс", "Модератор адресных баз", desc)
    assert h_msk == h_spb == h_base

    # Different role must produce a different hash
    h_other = compute_vacancy_content_hash("Яндекс", "Оператор чата (Москва)", desc)
    assert h_other != h_msk


def test_groq_429_retry_and_quota_not_consumed_on_failure(monkeypatch):
    from unittest.mock import MagicMock
    import src.vacancies.antifraud as antifraud_mod

    monkeypatch.setattr(settings, "LLM_API_KEY", "test-key")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "FL_LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setattr(settings, "LLM_MAX_CALLS_PER_DAY", 95)

    sleep_calls = []

    async def _fast_sleep(sec):
        sleep_calls.append(sec)

    monkeypatch.setattr(antifraud_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(antifraud_mod, "_GROQ_LAST_CALL_MONOTONIC", 0.0)
    antifraud_mod._GROQ_LAST_CALL_MONOTONIC_BY_MODEL.clear()

    async def _run_case(responses):
        FL_LLM_DAILY_QUOTA.reset()
        idx = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal idx
            resp = responses[min(idx, len(responses) - 1)]
            idx += 1
            return resp

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            res = await analyze_freelance_lead(
                title="Нужен Python-скрипт для парсинга каталога",
                body="Собрать товары и цены в CSV, бюджет 5000 руб.",
                source="Kwork",
                budget="5000 ₽",
                client=client,
            )
        return res, idx

    # Case 1: 429 with Retry-After -> 1 retry -> 200 OK -> quota consumed once
    ok_body = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "is_junk": False,
                            "ai_solvable": True,
                            "ai_verdict": "Закрывается с ИИ",
                            "summary_ru": "Парсер каталога на Python.",
                        }
                    )
                }
            }
        ]
    }
    res_ok, attempts_ok = asyncio.run(
        _run_case(
            [
                httpx.Response(429, headers={"Retry-After": "2"}, json={"error": "rate_limit"}),
                httpx.Response(200, json=ok_body),
            ]
        )
    )
    assert attempts_ok == 2
    assert res_ok.used_llm is True
    assert FL_LLM_DAILY_QUOTA.current_count() == 1
    assert 2.0 in sleep_calls

    # Case 2: 429 twice -> gives up after 1 retry -> quota NOT consumed
    res_fail, attempts_fail = asyncio.run(
        _run_case(
            [
                httpx.Response(429, json={"error": "rate_limit"}),
                httpx.Response(429, json={"error": "rate_limit"}),
            ]
        )
    )
    assert attempts_fail == 2
    assert res_fail.used_llm is False
    assert res_fail.fallback_reason == "http_429"
    assert FL_LLM_DAILY_QUOTA.current_count() == 0
    FL_LLM_DAILY_QUOTA.reset()


def test_persistent_pending_teasers_and_seen_source(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock
    from src.bot import enqueue_public_teaser_to_db, process_pending_teasers

    storage = InMemoryVacancyStorage()

    async def _run():
        await storage.init()

        # 1. Test source persistence in fl_seen_hashes
        await storage.save_fl_seen_hashes(
            {"h_kwork", "h_tg"},
            max_keep=100,
            sources_by_hash={"h_kwork": "Kwork", "h_tg": "TG @freelancetaverna"},
        )
        assert storage._fl_seen_sources["h_kwork"] == "Kwork"
        assert storage._fl_seen_sources["h_tg"] == "TG @freelancetaverna"

        # 2. Test persistent llm_daily_usage sync
        LLM_DAILY_QUOTA.reset()
        await LLM_DAILY_QUOTA.consume_persistent(storage)
        await LLM_DAILY_QUOTA.consume_persistent(storage)
        LLM_DAILY_QUOTA.reset()
        synced = await LLM_DAILY_QUOTA.sync_from_storage(storage)
        assert synced == 2
        assert LLM_DAILY_QUOTA.current_count() == 2

        # 3. Test fl_pending_teasers: enqueue due & future, send due, fail after 3 attempts
        lead_due = {
            "url_hash": "hash_due_1",
            "title": "Сделать бота для заявок",
            "source": "Kwork",
            "budget": "10 000 ₽",
            "url": "https://kwork.ru/projects/1",
        }
        lead_fail = {
            "url_hash": "hash_fail_2",
            "title": "Сверстать лендинг",
            "source": "Kwork",
            "budget": "8 000 ₽",
            "url": "https://kwork.ru/projects/2",
        }
        await enqueue_public_teaser_to_db(storage, "-100999", lead_due, delay_sec=0)
        await enqueue_public_teaser_to_db(storage, "-100999", lead_fail, delay_sec=0)
        # Enqueue a future teaser (should not be fetched yet)
        await storage.enqueue_pending_teaser(
            "hash_future_3",
            json.dumps({"channel_id": "-100999", "text": "future"}),
            datetime.now(timezone.utc) + timedelta(minutes=20),
        )

        sent_labels = []
        fail_send = False

        async def _fake_send(bot_obj, label="", **kwargs):
            if lead_fail["url_hash"][:8] in label or fail_send:
                return False
            sent_labels.append(label)
            return True

        monkeypatch.setattr("src.bot._send_message_with_retry", _fake_send)

        # Pass 1: hash_due_1 -> sent; hash_fail_2 -> attempts=1 (still pending)
        processed = await process_pending_teasers(MagicMock(), storage=storage)
        assert processed == 1
        assert len(sent_labels) == 1
        t_due = next(t for t in storage._pending_teasers if t.url_hash == "hash_due_1")
        t_fail = next(t for t in storage._pending_teasers if t.url_hash == "hash_fail_2")
        t_fut = next(t for t in storage._pending_teasers if t.url_hash == "hash_future_3")
        assert t_due.status == "sent"
        assert t_fail.status == "pending" and t_fail.attempts == 1
        assert t_fut.status == "pending"

        # Pass 2 & 3: hash_fail_2 fails 2 more times -> status='failed' at attempts=3
        await process_pending_teasers(MagicMock(), storage=storage)
        assert t_fail.status == "pending" and t_fail.attempts == 2
        await process_pending_teasers(MagicMock(), storage=storage)
        assert t_fail.status == "failed" and t_fail.attempts == 3

        # Pass 4: no more due pending teasers
        due_after = await storage.fetch_due_pending_teasers()
        assert due_after == []

    asyncio.run(_run())
    LLM_DAILY_QUOTA.reset()


def test_contextual_pre_filter_preserves_real_orders_and_blocks_ads():
    # Real order mentioning promo codes & webinar must NOT be blocked pre-LLM
    assert (
        is_obvious_fl_junk(
            "Нужен телеграм-бот с промокодами для вебинара",
            "Требуется разработать бота выдачи промокодов участникам вебинара, бюджет 15 000 р.",
            "15000 ₽",
        )
        is False
    )

    # Pure ad/infobiz without commercial order markers MUST be blocked pre-LLM
    assert (
        is_obvious_fl_junk(
            "Приглашаем на бесплатный вебинар",
            "Успейте зарегистрироваться и открыть ИП под ключ со скидкой!",
            "",
        )
        is True
    )


def test_fl_payments_recorded_in_storage():
    storage = InMemoryVacancyStorage()

    async def _run():
        await storage.init()
        await storage.record_fl_payment(
            user_id=123456,
            payload="sub_vip_30d",
            amount=250,
            currency="XTR",
            status="completed",
        )
        assert len(storage._fl_payments) == 1
        assert storage._fl_payments[0]["user_id"] == 123456
        assert storage._fl_payments[0]["payload"] == "sub_vip_30d"
        assert storage._fl_payments[0]["amount"] == 250
        assert storage._fl_payments[0]["currency"] == "XTR"

    asyncio.run(_run())


def test_split_groq_models_and_independent_quotas(monkeypatch):
    """Vacancies use LLM_MODEL (120b) + LLM_DAILY_QUOTA; freelance uses FL_LLM_MODEL (20b) + FL_LLM_DAILY_QUOTA."""
    from src.vacancies.antifraud import evaluate_vacancy_antifraud
    from src.vacancies.models import NormalizedVacancy
    from src.vacancies.storage import set_vacancy_storage

    storage = InMemoryVacancyStorage()
    seen_models = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body["model"]
        seen_models.append(model)
        if model == "openai/gpt-oss-120b":
            content = json.dumps(
                {
                    "is_bait_and_switch": False,
                    "is_real_remote": True,
                    "requires_voice_calls": False,
                    "requires_sales": False,
                    "is_courier_or_field": False,
                    "no_experience_ok": True,
                    "requires_portfolio": False,
                    "quality_bonus": 5,
                    "short_reason": "clean chat support",
                    "one_line_summary": "Удалённая поддержка клиентов в чате без звонков и продаж.",
                },
                ensure_ascii=False,
            )
        else:
            content = json.dumps(
                {
                    "is_junk": False,
                    "ai_solvable": True,
                    "ai_verdict": "Закрывается с ИИ",
                    "summary_ru": "Разработка Telegram-бота на Python.",
                },
                ensure_ascii=False,
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(settings, "LLM_API_KEY", "k_split")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setattr(settings, "FL_LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setattr(settings, "LLM_MAX_CALLS_PER_DAY", 1)

    async def _run():
        await storage.init()
        set_vacancy_storage(storage)
        LLM_DAILY_QUOTA.reset()
        FL_LLM_DAILY_QUOTA.reset()
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                # 1. Freelance call uses 20b and exhausts FL quota (limit=1), leaving vac quota intact
                fl_res = await analyze_freelance_lead(
                    title="Нужен Python-бот для Telegram",
                    body="Сделать бота для заявок, бюджет 10000 руб.",
                    source="Kwork",
                    budget="10000 ₽",
                    client=client,
                )
                assert fl_res.used_llm is True
                assert FL_LLM_DAILY_QUOTA.current_count() == 1
                assert LLM_DAILY_QUOTA.current_count() == 0

                # Second freelance call is blocked by FL quota
                fl_res2 = await analyze_freelance_lead(
                    title="Нужен парсер цен",
                    body="Собрать каталог в CSV, бюджет 8000 руб.",
                    source="Kwork",
                    budget="8000 ₽",
                    client=client,
                )
                assert fl_res2.used_llm is False
                assert fl_res2.fallback_reason == "quota_exhausted"

                # 2. Vacancy call still succeeds using 120b and its own independent quota
                vac = NormalizedVacancy(
                    source="tg",
                    external_id="split_v1",
                    content_hash="h_split_v1",
                    title="Оператор чата поддержки",
                    description_clean="Обработка входящих обращений по банкротству физлиц (БФЛ) в CRM.",
                    categories=["support_chat"],
                )
                vac_res = await evaluate_vacancy_antifraud(
                    vac,
                    storage=storage,
                    client=client,
                    llm_api_key=settings.LLM_API_KEY,
                    llm_base_url=settings.LLM_BASE_URL,
                    llm_model=settings.LLM_MODEL,
                    use_llm=True,
                    max_llm_calls_per_day=1,
                )
                assert vac_res.llm_checked is True
                assert LLM_DAILY_QUOTA.current_count() == 1
                assert FL_LLM_DAILY_QUOTA.current_count() == 1

            # 3. Verify per-model persistent storage sync
            LLM_DAILY_QUOTA.reset()
            FL_LLM_DAILY_QUOTA.reset()
            assert await LLM_DAILY_QUOTA.sync_from_storage(storage, model="openai/gpt-oss-120b") == 1
            assert await FL_LLM_DAILY_QUOTA.sync_from_storage(storage, model="openai/gpt-oss-20b") == 1
        finally:
            set_vacancy_storage(None)
            LLM_DAILY_QUOTA.reset()
            FL_LLM_DAILY_QUOTA.reset()

    asyncio.run(_run())
    assert seen_models == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
