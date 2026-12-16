import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

import src.bot as bot_module
from src.fl_ai import FreelanceAIResult, is_obvious_fl_junk
from src.scraper import (
    compute_fl_content_hash,
    compute_url_hash,
    fetch_kwork,
    parse_kwork_category_ids,
)
from src.vacancies.antifraud import (
    FL_LLM_DAILY_QUOTA,
    LLM_DAILY_QUOTA,
    analyze_vacancy_heuristics,
    evaluate_vacancy_antifraud,
)
from src.vacancies.models import NormalizedVacancy, detect_vacancy_categories
from src.vacancies.router import _build_vac_status_text
from src.vacancies.sources.budu import parse_budu_vacancies_html
from src.vacancies.sources.kadrof import parse_kadrof_work_html
from src.vacancies.storage import InMemoryVacancyStorage, set_vacancy_storage


def test_digest_posts_rejected_before_llm():
    v1 = NormalizedVacancy(
        source="tg",
        external_id="dig-1",
        content_hash="ch-dig-1",
        title="Подборка Junior/Стажёр вакансий на удалёнке",
        description_clean="Собрали свежие позиции для новичков в поддержке и модерации.",
        categories=["support_chat"],
        work_format_ids=["REMOTE"],
    )
    v2 = NormalizedVacancy(
        source="tg",
        external_id="dig-2",
        content_hash="ch-dig-2",
        title="ПАКЕТ ВАКАНСИЙ #ТЕКСТОДРОМ",
        description_clean="Копирайтер, редактор, контент-менеджер удалённо.",
        categories=["moderator"],
        work_format_ids=["REMOTE"],
    )
    v3 = NormalizedVacancy(
        source="tg",
        external_id="dig-3",
        content_hash="ch-dig-3",
        title="Свежие удалённые позиции недели",
        description_clean=(
            "• Модератор чата | Компания Альфа\n"
            "• Оператор поддержки | Компания Бета\n"
            "• Ассистент руководителя | Компания Гамма\n"
            "• Редактор блога | Компания Дельта\n"
            "• Контент-менеджер | Компания Эпсилон\n"
        ),
        categories=["support_chat", "moderator"],
        work_format_ids=["REMOTE"],
    )

    async def _check():
        storage = InMemoryVacancyStorage()
        for vac in (v1, v2, v3):
            res = analyze_vacancy_heuristics(vac)
            assert res.bait_verdict == "rejected"
            full_res = await evaluate_vacancy_antifraud(
                vacancy=vac,
                storage=storage,
                use_llm=True,
                llm_api_key="test-key",
                llm_base_url="https://api.groq.com/openai/v1",
                llm_model="openai/gpt-oss-120b",
            )
            assert full_res.bait_verdict == "rejected"
            assert full_res.llm_checked is False

    asyncio.run(_check())


def test_ai_assistant_footer_does_not_trigger_assistant_category():
    cats_footer = detect_vacancy_categories(
        "Python Backend Developer",
        "Разработка сервисов на Python. Софи - первый ai ассистент для автооткликов на вакансии!",
    )
    assert "assistant" not in cats_footer
    assert "it" in cats_footer

    cats_bot = detect_vacancy_categories(
        "Таргетолог",
        "Наш бот-ассистент и ии-ассистент помогут найти работу.",
    )
    assert "assistant" not in cats_bot

    cats_real = detect_vacancy_categories(
        "Личный ассистент руководителя",
        "Помощь с календарём, таблицами и перепиской, полностью удалённо.",
    )
    assert "assistant" in cats_real


def test_fl_min_budget_rub_and_pii_geolock():
    assert is_obvious_fl_junk("Сделать парсер", "Нужен простой парсер сайта", "500 ₽") is True
    assert is_obvious_fl_junk("Написать скрипт", "Автоматизация таблиц", "1000 руб") is True
    assert is_obvious_fl_junk("[TASK] US only: share a tax return", "Send us a copy of your W-2", "$50") is True
    assert is_obvious_fl_junk("Тестировать AI Studio", "Получи бесплатный подарок за отзыв", "По договорённости") is True

    # Good orders must pass
    assert is_obvious_fl_junk("Нужен Telegram-бот", "Сделать бота для магазина с оплатой", "20 000 ₽") is False
    assert is_obvious_fl_junk("Карточки для Ozon с ИИ", "Нужен дизайнер на 10 карточек", "По договорённости") is False


def test_fl_content_dedup_blocks_repost_and_kwork_counter_change():
    # Canonical URL hash strips tracking query params on Kwork / TG
    assert compute_url_hash("https://kwork.ru/projects/999/view?ref=abc") == compute_url_hash(
        "https://kwork.ru/projects/999/view"
    )
    assert compute_url_hash("https://t.me/freelancechoice/101?single") == compute_url_hash(
        "https://t.me/freelancechoice/101"
    )

    # Same content with changed offer counters produces identical content_hash
    ch1 = compute_fl_content_hash(
        "Нужен парсер Wildberries",
        "Собрать цены конкурентов в CSV. Откликов: 14",
    )
    ch2 = compute_fl_content_hash(
        "Нужен парсер Wildberries",
        "Собрать цены конкурентов в CSV. Откликов: 15",
    )
    assert ch1 == ch2

    async def _run():
        storage = InMemoryVacancyStorage()
        set_vacancy_storage(storage)
        bot_module._SEEN_FL_CONTENT_HASHES.clear()

        lead_a = {
            "title": "[Свежая съёмка] Карточки для Ozon с ИИ",
            "company": "Telegram @chan1",
            "url": "https://t.me/chan1/100",
            "url_hash": compute_url_hash("https://t.me/chan1/100"),
            "stack": "design, ai",
            "budget": "15 000 ₽",
            "source": "tg_freelance",
            "raw_content": "Ищем дизайнера сделать 10 карточек для Ozon с помощью нейросетей.",
        }
        lead_b_repost = {
            "title": "[Свежая съёмка] Карточки для Ozon с ИИ",
            "company": "Telegram @chan2",
            "url": "https://t.me/chan2/555",
            "url_hash": compute_url_hash("https://t.me/chan2/555"),
            "stack": "design, ai",
            "budget": "15 000 ₽",
            "source": "tg_freelance",
            "raw_content": "Ищем дизайнера сделать 10 карточек для Ozon с помощью нейросетей.",
        }

        ai_mock = AsyncMock(
            return_value=FreelanceAIResult(
                is_junk=False,
                ai_solvable=True,
                ai_verdict="Закрывается с ИИ",
                summary_ru="Сделать 10 карточек Ozon.",
                used_llm=True,
            )
        )
        dummy_bot = MagicMock()
        seen_ids: set[str] = set()
        try:
            with (
                patch.object(bot_module, "init_db", new=AsyncMock()),
                patch.object(bot_module, "save_leads_to_db", new=AsyncMock()),
                patch.object(bot_module, "save_sent_hashes"),
                patch.object(bot_module, "fetch_kwork", new=AsyncMock(return_value=[])),
                patch.object(
                    bot_module,
                    "fetch_telegram_public_channels",
                    new=AsyncMock(return_value=[lead_a, lead_b_repost]),
                ),
                patch.object(bot_module, "fetch_reddit_freelance", new=AsyncMock(return_value=[])),
                patch.object(bot_module, "analyze_freelance_lead", new=ai_mock),
                patch.object(bot_module, "_send_message_with_retry", new=AsyncMock(return_value=True)),
                patch.object(bot_module.settings, "VIP_CHANNEL_ID", "-100111"),
                patch.object(bot_module.settings, "PUBLIC_CHANNEL_ID", "@pub_test"),
            ):
                sent = await bot_module.run_fl_radar_cycle(
                    seen_ids=seen_ids,
                    silent=False,
                    bot_instance=dummy_bot,
                    public_delay_sec=60.0,
                )
            assert sent == 1
            assert ai_mock.await_count == 1
            assert lead_a["url_hash"] in seen_ids
            assert lead_b_repost["url_hash"] in seen_ids
            assert storage._fl_seen_sources.get(lead_a["url_hash"]) == "tg_freelance"
            assert storage._fl_seen_sources.get(lead_b_repost["url_hash"]) == "tg_freelance"
            assert len(storage._fl_seen_content_hashes) == 1
        finally:
            set_vacancy_storage(None)
            bot_module._SEEN_FL_CONTENT_HASHES.clear()

    asyncio.run(_run())


def test_reddit_fail_closed_on_llm_fallback():
    async def _run():
        storage = InMemoryVacancyStorage()
        set_vacancy_storage(storage)
        bot_module._SEEN_FL_CONTENT_HASHES.clear()

        reddit_lead = {
            "title": "[HIRING] Build a Python automation script",
            "company": "Reddit r/forhire",
            "url": "https://www.reddit.com/r/forhire/comments/abc123/test/",
            "url_hash": compute_url_hash("https://www.reddit.com/r/forhire/comments/abc123/test/"),
            "stack": "python",
            "budget": "$100",
            "source": "reddit",
            "raw_content": "Need a Python script to scrape data and send emails.",
        }
        dummy_bot = MagicMock()
        send_mock = AsyncMock(return_value=True)

        try:
            # 1. Quota exhausted -> fail-closed AND do NOT mark url_hash as seen
            seen_quota: set[str] = set()
            with (
                patch.object(bot_module, "init_db", new=AsyncMock()),
                patch.object(bot_module, "save_leads_to_db", new=AsyncMock()),
                patch.object(bot_module, "save_sent_hashes"),
                patch.object(bot_module, "fetch_kwork", new=AsyncMock(return_value=[])),
                patch.object(bot_module, "fetch_telegram_public_channels", new=AsyncMock(return_value=[])),
                patch.object(bot_module, "fetch_reddit_freelance", new=AsyncMock(return_value=[dict(reddit_lead)])),
                patch.object(
                    bot_module,
                    "analyze_freelance_lead",
                    new=AsyncMock(
                        return_value=FreelanceAIResult(
                            is_junk=False,
                            ai_solvable=False,
                            ai_verdict="Ручная оценка",
                            summary_ru="fallback",
                            used_llm=False,
                            fallback_reason="quota_exhausted",
                        )
                    ),
                ),
                patch.object(bot_module, "_send_message_with_retry", new=send_mock),
                patch.object(bot_module.settings, "VIP_CHANNEL_ID", "-100111"),
                patch.object(bot_module.settings, "PUBLIC_CHANNEL_ID", ""),
            ):
                sent1 = await bot_module.run_fl_radar_cycle(
                    seen_ids=seen_quota, silent=False, bot_instance=dummy_bot
                )
            assert sent1 == 0
            assert send_mock.await_count == 0
            assert reddit_lead["url_hash"] not in seen_quota

            # 2. API error fallback -> fail-closed AND mark url_hash as seen with source='reddit'
            seen_err: set[str] = set()
            with (
                patch.object(bot_module, "init_db", new=AsyncMock()),
                patch.object(bot_module, "save_leads_to_db", new=AsyncMock()),
                patch.object(bot_module, "save_sent_hashes"),
                patch.object(bot_module, "fetch_kwork", new=AsyncMock(return_value=[])),
                patch.object(bot_module, "fetch_telegram_public_channels", new=AsyncMock(return_value=[])),
                patch.object(bot_module, "fetch_reddit_freelance", new=AsyncMock(return_value=[dict(reddit_lead)])),
                patch.object(
                    bot_module,
                    "analyze_freelance_lead",
                    new=AsyncMock(
                        return_value=FreelanceAIResult(
                            is_junk=False,
                            ai_solvable=False,
                            ai_verdict="Ручная оценка",
                            summary_ru="fallback",
                            used_llm=False,
                            fallback_reason="http_error",
                        )
                    ),
                ),
                patch.object(bot_module, "_send_message_with_retry", new=send_mock),
                patch.object(bot_module.settings, "VIP_CHANNEL_ID", "-100111"),
                patch.object(bot_module.settings, "PUBLIC_CHANNEL_ID", ""),
            ):
                sent2 = await bot_module.run_fl_radar_cycle(
                    seen_ids=seen_err, silent=False, bot_instance=dummy_bot
                )
            assert sent2 == 0
            assert send_mock.await_count == 0
            assert reddit_lead["url_hash"] in seen_err
            assert storage._fl_seen_sources.get(reddit_lead["url_hash"]) == "reddit"
        finally:
            set_vacancy_storage(None)
            bot_module._SEEN_FL_CONTENT_HASHES.clear()

    asyncio.run(_run())


def test_kadrof_and_budu_parsers_and_kwork_multi_categories():
    # 1. Kadrof HTML fixture
    kadrof_html = """
    <div class="post-list">
      <div class="post project-list">
        <div class="date">16.12.2026 в 11:52</div>
        <div class="project-title">
          <h6><a href="/work/112530">Оператор чата поддержки (удалённо)</a></h6>
          <div class="budget"><span class="fix-budget">45000&nbsp;₽</span></div>
        </div>
        <div class="clear"></div>
        Отвечать клиентам в чате без звонков и продаж.
        <div class="project-info">
          <div class="poster"><a href="/userprofile/view/1">Антонина</a></div>
        </div>
      </div>
    </div>
    """
    k_vacs, k_raw, k_skip = parse_kadrof_work_html(kadrof_html)
    assert k_raw == 1 and k_skip == 0 and len(k_vacs) == 1
    assert k_vacs[0].source == "kadrof"
    assert k_vacs[0].external_id == "112530"
    assert k_vacs[0].salary_from == 45000
    assert k_vacs[0].employer_name == "Антонина"
    assert "support_chat" in k_vacs[0].categories

    # 2. Budu Transit JSON fixture (1 remote, 1 office)
    transit_payload = [
        "^ ",
        "~:vacancy/id",
        [
            "^ ",
            "~u11111111-1111-1111-1111-111111111111",
            [
                "^ ",
                "~:vacancy/title",
                "Модератор сообщества",
                "~:vacancy/summary",
                "Модерация комментариев и чатов",
                "~:vacancy/remote?",
                True,
                "~:vacancy/salary",
                [50000, 70000],
                "~:company/name",
                "Студия Альфа",
                "~:vacancy/url",
                "https://budu.jobs/vacancy/11111111-1111-1111-1111-111111111111",
            ],
            "~u22222222-2222-2222-2222-222222222222",
            [
                "^ ",
                "~:vacancy/title",
                "Администратор в офис",
                "~:vacancy/summary",
                "Работа на ресепшене в Москве",
                "~:vacancy/remote?",
                False,
                "~:company/name",
                "Офис Плюс",
            ],
        ],
    ]
    b64 = base64.b64encode(json.dumps(transit_payload).encode("utf-8")).decode("ascii")
    budu_html = f"<script>window.INITIAL_APP_STATE = '{b64}';</script>"
    b_vacs, b_raw, b_skip = parse_budu_vacancies_html(budu_html)
    assert b_raw == 2 and b_skip == 0 and len(b_vacs) == 1
    assert b_vacs[0].source == "budu"
    assert b_vacs[0].external_id == "11111111-1111-1111-1111-111111111111"
    assert b_vacs[0].salary_from == 50000 and b_vacs[0].salary_to == 70000
    assert "moderator" in b_vacs[0].categories

    # 3. Kwork multi-category fetch (11,15) with dedup
    assert parse_kwork_category_ids("11, 15, 11") == ["11", "15"]

    def _make_kwork_html(wants):
        state = {"wantsListData": {"wants": wants}}
        return f"<script>window.stateData = {json.dumps(state)};</script>"

    async def _run_kwork():
        def handler(request: httpx.Request) -> httpx.Response:
            if "c=11" in str(request.url):
                return httpx.Response(
                    200,
                    text=_make_kwork_html(
                        [
                            {
                                "id": 101,
                                "name": "Сделать Telegram-бота на Python",
                                "description": "Нужен бот для приёма заявок",
                                "priceLimit": 15000,
                                "status": "active",
                                "kwork_count": 3,
                            },
                            {
                                "id": 102,
                                "name": "Парсер каталога товаров Python",
                                "description": "Собрать товары в Excel",
                                "priceLimit": 10000,
                                "status": "active",
                                "kwork_count": 2,
                            },
                        ]
                    ),
                )
            return httpx.Response(
                200,
                text=_make_kwork_html(
                    [
                        # Duplicate want_id=101 across categories
                        {
                            "id": 101,
                            "name": "Сделать Telegram-бота на Python",
                            "description": "Нужен бот для приёма заявок",
                            "priceLimit": 15000,
                            "status": "active",
                            "kwork_count": 3,
                        },
                        {
                            "id": 201,
                            "name": "Дизайн лендинга в Figma + AI",
                            "description": "Нужен современный дизайн лендинга для SaaS",
                            "priceLimit": 20000,
                            "status": "active",
                            "kwork_count": 4,
                        },
                    ]
                ),
            )

        stats: dict = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            leads = await fetch_kwork(
                client,
                category_ids=["11", "15"],
                max_per_category=15,
                delay_sec=0.0,
                stats_out=stats,
            )
        assert stats["status"] == "OK"
        assert stats["raw"] == 4
        ids = [lead["url"] for lead in leads]
        assert "https://kwork.ru/projects/101/view" in ids
        assert "https://kwork.ru/projects/102/view" in ids
        assert len(ids) == len(set(ids))

    asyncio.run(_run_kwork())


def test_admin_status_shows_split_groq_and_pending_teasers():
    async def _run():
        storage = InMemoryVacancyStorage()
        now = datetime.now(timezone.utc)
        await storage.enqueue_pending_teaser("h1", '{"text":"a"}', now + timedelta(minutes=10))
        await storage.enqueue_pending_teaser("h2", '{"text":"b"}', now - timedelta(minutes=5))
        await storage.enqueue_pending_teaser("h3", '{"text":"c"}', now - timedelta(minutes=5))
        await storage.mark_pending_teaser_sent(2)
        await storage.mark_pending_teaser_failed(3, max_attempts=1)

        prev_vac = LLM_DAILY_QUOTA._count
        prev_fl = FL_LLM_DAILY_QUOTA._count
        try:
            LLM_DAILY_QUOTA._count = 12
            FL_LLM_DAILY_QUOTA._count = 34
            text = await _build_vac_status_text(storage)
            assert "120b (вакансии): <b>12/95</b>" in text
            assert "20b (фриланс): <b>34/95</b>" in text
            assert "pending <b>1</b> / sent <b>1</b> / failed <b>1</b>" in text
            assert "<tg-emoji" not in text
        finally:
            LLM_DAILY_QUOTA._count = prev_vac
            FL_LLM_DAILY_QUOTA._count = prev_fl

    asyncio.run(_run())
