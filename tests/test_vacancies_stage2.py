from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from src.config import settings
from src.vacancies.models import (
    NormalizedVacancy,
    compute_vacancy_content_hash,
    detect_vacancy_categories,
    extract_ru_salary_range,
)
from src.vacancies.router import handle_peek_vacancies
from src.vacancies.sources.hh_client import fetch_hh_remote_vacancies
from src.vacancies.sources.tg_jobs import fetch_tg_job_channels
from src.vacancies.storage import InMemoryVacancyStorage


def _make_user(user_id: int, username: str = "tester", full_name: str = "Test User"):
    return SimpleNamespace(
        id=user_id,
        username=username,
        full_name=full_name,
        first_name=full_name,
        last_name=None,
    )


def _make_message(user, text: str = ""):
    return SimpleNamespace(
        from_user=user,
        text=text,
        bot=SimpleNamespace(send_message=AsyncMock()),
        answer=AsyncMock(),
    )


def _cmd(name: str, args: str | None = None):
    return SimpleNamespace(command=name, args=args)


# ---------------------------------------------------------------------------
# 1. compute_vacancy_content_hash
# ---------------------------------------------------------------------------


def test_content_hash_normalization_case_yo_and_punctuation():
    h1 = compute_vacancy_content_hash(
        "ООО «Ромашка»",
        "Удалённый модератор чата!",
        "Работа из дома, график 5/2. Опыт не обязателен — обучим всему с нуля.",
    )
    h2 = compute_vacancy_content_hash(
        "ооо ромашка",
        "Удаленный   модератор чата",
        "работа из дома график 5 2 опыт не обязателен обучим всему с нуля",
    )
    h3 = compute_vacancy_content_hash(
        "Другая компания",
        "Удалённый модератор чата",
        "Работа из дома, график 5/2.",
    )
    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 64


# ---------------------------------------------------------------------------
# 2. extract_ru_salary_range
# ---------------------------------------------------------------------------


def test_extract_ru_salary_range_variants():
    assert extract_ru_salary_range("Зарплата от 45 000 ₽ на руки") == (45000, None, "RUR")
    assert extract_ru_salary_range("Вилка 50-70к, удалёнка") == (50000, 70000, "RUR")
    assert extract_ru_salary_range("Оплата 60 000 - 80 000 руб.") == (60000, 80000, "RUR")
    assert extract_ru_salary_range("Доход до 90 тыс") == (None, 90000, "RUR")
    assert extract_ru_salary_range("50–70 тыс. руб в месяц") == (50000, 70000, "RUR")
    assert extract_ru_salary_range("зп 60к, без опыта") == (60000, 60000, "RUR")
    assert extract_ru_salary_range("Фикс 60 000 руб/мес") == (60000, 60000, "RUR")


def test_extract_ru_salary_range_ignores_years_and_empty():
    assert extract_ru_salary_range("") == (None, None, "RUR")
    assert extract_ru_salary_range("Вакансия актуальна в 2026 году, звоните +7 999 123 45 67") == (
        None,
        None,
        "RUR",
    )
    assert extract_ru_salary_range("Бонус 5 000 ₽ за приведенного друга") == (None, None, "RUR")


# ---------------------------------------------------------------------------
# 3. detect_vacancy_categories
# ---------------------------------------------------------------------------


def test_detect_vacancy_categories_all_buckets():
    assert "support_chat" in detect_vacancy_categories("Специалист чат-поддержки")
    assert "moderator" in detect_vacancy_categories("Контент-менеджер и модератор Telegram-канала")
    assert "assistant" in detect_vacancy_categories("Личный помощник / бизнес-ассистент")
    assert "it" in detect_vacancy_categories("Python Backend разработчик")
    assert "design_marketing" in detect_vacancy_categories("SMM-специалист и таргетолог")
    assert "sales" in detect_vacancy_categories("Менеджер по продажам B2B")
    assert detect_vacancy_categories("Диспетчер на домашнем ПК", "Простая работа с таблицами") == ["other"]


# ---------------------------------------------------------------------------
# 4. fetch_hh_remote_vacancies
# ---------------------------------------------------------------------------


def test_hh_client_headers_and_two_phase_filtering():
    captured_headers = []
    detail_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        if request.url.path == "/vacancies":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "101",
                            "name": "Already Known Vacancy",
                            "employer": {"id": "e1", "name": "Known Corp"},
                        },
                        {
                            "id": "102",
                            "name": "Blocked Employer Vacancy",
                            "employer": {"id": "bad_emp", "name": "Scam LLC"},
                        },
                        {
                            "id": "103",
                            "name": "Оператор чата поддержки",
                            "employer": {"id": "e3", "name": "GoodTech"},
                            "salary": {"from": 55000, "to": 70000, "currency": "RUB"},
                            "area": {"name": "Москва"},
                            "alternate_url": "https://hh.ru/vacancy/103",
                            "published_at": "2026-12-08T09:00:00+0300",
                            "snippet": {"requirement": "Грамотная речь", "responsibility": "Ответы в чате"},
                        },
                    ]
                },
            )
        if request.url.path == "/vacancies/103":
            detail_calls.append("103")
            return httpx.Response(
                200,
                json={
                    "id": "103",
                    "name": "Оператор чата поддержки",
                    "employer": {"id": "e3", "name": "GoodTech"},
                    "salary": {"from": 55000, "to": 70000, "currency": "RUB"},
                    "area": {"name": "Москва"},
                    "alternate_url": "https://hh.ru/vacancy/103",
                    "published_at": "2026-12-08T09:00:00+0300",
                    "work_format": [{"id": "REMOTE", "name": "Удалённо"}],
                    "description": "<p>Ищем <b>специалиста поддержки</b> в чат. Без звонков &amp; продаж!</p>",
                },
            )
        return httpx.Response(404)

    async def _run():
        stats = {}
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            items = await fetch_hh_remote_vacancies(
                client=client,
                user_agent="LeadRadarBot/1.0 (test@example.com)",
                access_token="secret_tok_123",
                known_external_ids={"101"},
                blocked_employer_ids={"bad_emp"},
                detail_delay_sec=0.0,
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())

    assert len(items) == 1
    assert detail_calls == ["103"]
    assert stats["raw_count"] == 3
    assert stats["skipped_known"] == 1
    assert stats["skipped_blocked"] == 1
    assert stats["detail_fetched"] == 1
    assert stats["detail_fallbacks"] == 0

    # Headers check (httpx normalizes header names to lowercase)
    assert len(captured_headers) == 2
    for hdrs in captured_headers:
        assert hdrs["hh-user-agent"] == "LeadRadarBot/1.0 (test@example.com)"
        assert hdrs["authorization"] == "Bearer secret_tok_123"

    v = items[0]
    assert v.source == "hh"
    assert v.external_id == "103"
    assert v.employer_id == "e3"
    assert v.employer_name == "GoodTech"
    assert v.salary_from == 55000
    assert v.salary_to == 70000
    assert v.currency == "RUR"
    assert v.city_or_region == "Москва"
    assert v.work_format_ids == ["REMOTE"]
    assert "<p>" not in v.description_clean
    assert "Без звонков & продаж!" in v.description_clean
    assert "support_chat" in v.categories
    assert v.published_at is not None


def test_hh_client_phase2_403_captcha_fallback_stops_further_details():
    detail_attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/vacancies":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "201",
                            "name": "Python разработчик",
                            "employer": {"id": "e10", "name": "Alpha"},
                            "work_format": [{"id": "REMOTE"}],
                            "snippet": {
                                "requirement": "Опыт с <highlighttext>Python</highlighttext>",
                                "responsibility": "Разработка API",
                            },
                        },
                        {
                            "id": "202",
                            "name": "QA тестировщик",
                            "employer": {"id": "e11", "name": "Beta"},
                            "snippet": {
                                "requirement": "Автотесты",
                                "responsibility": "Проверка релизов",
                            },
                        },
                    ]
                },
            )
        detail_attempts.append(request.url.path)
        return httpx.Response(
            403,
            json={"errors": [{"type": "captcha_required"}]},
        )

    async def _run():
        stats = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_hh_remote_vacancies(
                client=client,
                user_agent="LeadRadarBot/1.0 (test@example.com)",
                detail_delay_sec=0.0,
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())

    assert len(items) == 2
    assert detail_attempts == ["/vacancies/201"]  # stopped after 403
    assert stats["detail_rate_limited"] is True
    assert stats["detail_fallbacks"] == 2
    assert stats["detail_fetched"] == 0
    assert "Python" in items[0].description_clean
    assert "<highlighttext>" not in items[0].description_clean
    assert "it" in items[0].categories
    assert "Автотесты" in items[1].description_clean


def test_hh_client_phase1_429_returns_empty_gracefully():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Too Many Requests")

    async def _run():
        stats = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_hh_remote_vacancies(
                client=client,
                user_agent="LeadRadarBot/1.0 (test@example.com)",
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())
    assert items == []
    assert any("429" in e for e in stats["errors"])


# ---------------------------------------------------------------------------
# 5. fetch_tg_job_channels
# ---------------------------------------------------------------------------


def _build_tg_html(posts: list[tuple[str, str, str]]) -> str:
    blocks = []
    for data_post, dt_iso, body_html in posts:
        blocks.append(
            f"""
            <div class="tgme_widget_message" data-post="{data_post}">
              <div class="tgme_widget_message_bubble">
                <div class="tgme_widget_message_text">{body_html}</div>
                <a class="tgme_widget_message_date" href="https://t.me/{data_post}">
                  <time datetime="{dt_iso}"></time>
                </a>
              </div>
            </div>
            """
        )
    return "<html><body>" + "\n".join(blocks) + "</body></html>"


def test_tg_jobs_parses_and_filters_promo_old_short_and_known():
    now = datetime.now(timezone.utc)
    fresh_iso = (now - timedelta(hours=3)).isoformat()
    old_iso = (now - timedelta(hours=72)).isoformat()

    html_fixture = _build_tg_html(
        [
            # Valid fresh post
            (
                "remote_ru/1001",
                fresh_iso,
                "🔥 #вакансия Оператор чата поддержки (удалённо)<br>"
                "Зарплата 50-70к на руки, график 2/2.<br>"
                "Обязанности: отвечать клиентам в чате без холодных звонков. Оформление по ТК РФ.",
            ),
            # Promo post (erid:)
            (
                "remote_ru/1002",
                fresh_iso,
                "Курс по Python за 2 недели! Подпишись и получи скидку 50% на обучение. "
                "Отличные отзывы выпускников и помощь с трудоустройством. erid: 2VtzqABC123",
            ),
            # Promo post (#реклама)
            (
                "remote_ru/1003",
                fresh_iso,
                "Лучший сервис для фрилансеров и удаленщиков, попробуйте бесплатно прямо сейчас! "
                "Подробности по ссылке внутри нашего партнерского поста. #реклама",
            ),
            # Too old (>48h)
            (
                "remote_ru/1004",
                old_iso,
                "Модератор Telegram-канала, зарплата от 45 000 ₽. Полностью удалённая работа, "
                "гибкий график, дружная команда, стабильные выплаты дважды в месяц.",
            ),
            # Too short (<80 chars)
            (
                "remote_ru/1005",
                fresh_iso,
                "Ищем SMM-менеджера, 50к.",
            ),
            # Known post
            (
                "remote_ru/1006",
                fresh_iso,
                "Python разработчик на удалёнку, вилка 150 000 - 200 000 руб. "
                "Нужен опыт с FastAPI, PostgreSQL и Docker от 2 лет.",
            ),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://t.me/s/remote_ru")
        return httpx.Response(200, text=html_fixture)

    async def _run():
        stats = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_tg_job_channels(
                client=client,
                channels=["@remote_ru"],
                known_external_ids={"remote_ru/1006"},
                max_age_hours=48,
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())

    assert stats["channels_checked"] == 1
    assert stats["raw_count"] == 6
    assert stats["skipped_promo"] == 2
    assert stats["skipped_age"] == 1
    assert stats["skipped_short"] == 1
    assert stats["skipped_known"] == 1
    assert stats["fetched_count"] == 1

    v = items[0]
    assert v.source == "tg"
    assert v.external_id == "remote_ru/1001"
    assert v.employer_name == "@remote_ru"
    assert v.title.startswith("Оператор чата поддержки")
    assert v.salary_from == 50000
    assert v.salary_to == 70000
    assert v.currency == "RUR"
    assert v.city_or_region == "РФ / Удалённо"
    assert v.url == "https://t.me/remote_ru/1001"
    assert "support_chat" in v.categories
    assert len(v.content_hash) == 64


# ---------------------------------------------------------------------------
# 6. InMemoryVacancyStorage vacancy & blocklist methods
# ---------------------------------------------------------------------------


def test_inmemory_storage_vacancies_dedup_and_blocklist():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()

        v1 = NormalizedVacancy(
            source="hh",
            external_id="501",
            content_hash=compute_vacancy_content_hash("Acme", "QA", "Desc 1"),
            title="QA Engineer",
            employer_id="emp_42",
            employer_name="Acme",
            url="https://hh.ru/vacancy/501",
            description_clean="Desc 1",
            categories=["it"],
        )
        v2 = NormalizedVacancy(
            source="hh",
            external_id="502",
            content_hash=compute_vacancy_content_hash("Acme", "Backend", "Desc 2"),
            title="Backend Engineer",
            employer_id="emp_42",
            employer_name="Acme",
            url="https://hh.ru/vacancy/502",
            description_clean="Desc 2",
            categories=["it"],
        )

        # First insert: 2 new
        inserted1 = await storage.save_vacancies([v1, v2])
        assert inserted1 == 2

        # Duplicate insert: 0 new
        inserted2 = await storage.save_vacancies([v1])
        assert inserted2 == 0

        # Known IDs
        known = await storage.get_known_external_ids("hh", ["501", "502", "999"])
        assert known == {"501", "502"}
        assert await storage.get_known_external_ids("tg", ["501"]) == set()

        # Content hash & employer count
        assert await storage.exists_content_hash(v1.content_hash, hours=72) is True
        assert await storage.exists_content_hash("nonexistent_hash", hours=72) is False
        assert await storage.count_recent_by_employer("emp_42", hours=48) == 2
        assert await storage.count_recent_by_employer("other_emp", hours=48) == 0

        # List recent
        recent = await storage.list_recent_vacancies(limit=5, source="hh")
        assert len(recent) == 2
        assert await storage.list_recent_vacancies(limit=5, source="tg") == []

        # Blocklist
        await storage.add_blocklist_rule("employer_id", "bad_99", reason="scam", added_by=1001)
        await storage.add_blocklist_rule("keyword", "казино", reason="spam", added_by=1001)
        blocked = await storage.get_blocked_employer_ids()
        assert blocked == {"bad_99"}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. /peek_vacancies admin command
# ---------------------------------------------------------------------------


def test_peek_vacancies_blocks_non_admin(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)
    called = False

    async def fake_hh(*args, **kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr("src.vacancies.router.fetch_hh_remote_vacancies", fake_hh)

    async def _run():
        outsider = _make_user(7777, username="outsider")
        msg = _make_message(outsider)
        await handle_peek_vacancies(msg, _cmd("peek_vacancies", "all"))
        assert msg.answer.await_count == 0
        assert called is False

    asyncio.run(_run())


def test_peek_vacancies_admin_renders_escaped_html_and_stats(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)
    monkeypatch.setattr(settings, "VACANCY_TG_CHANNELS", "")

    async def fake_hh(*args, **kwargs):
        stats_out = kwargs.get("stats_out")
        if stats_out is not None:
            stats_out.update({"raw_count": 10, "fetched_count": 1, "detail_fallbacks": 1, "errors": []})
        return [
            NormalizedVacancy(
                source="hh",
                external_id="777",
                content_hash="abc",
                title='<script>alert("xss")</script> Модератор чата',
                employer_name="ООО <Тест & Ко>",
                salary_from=60000,
                salary_to=80000,
                currency="RUR",
                url="https://hh.ru/vacancy/777",
                work_format_ids=["REMOTE"],
                categories=["moderator", "support_chat"],
            )
        ]

    monkeypatch.setattr("src.vacancies.router.fetch_hh_remote_vacancies", fake_hh)

    async def _run():
        admin = _make_user(1001, username="admin")
        msg = _make_message(admin)
        await handle_peek_vacancies(msg, _cmd("peek_vacancies", "all"))

        assert msg.answer.await_count == 1
        html_out = msg.answer.await_args.args[0]
        assert "HH: raw 10 → fetched 1 (fallbacks 1)" in html_out
        assert "TG: каналы не заданы" in html_out
        assert "<script>" not in html_out
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_out
        assert "ООО &lt;Тест &amp; Ко&gt;" in html_out
        assert "60 000–80 000 ₽" in html_out
        assert "REMOTE" in html_out
        assert "#moderator" in html_out
        assert 'href="https://hh.ru/vacancy/777"' in html_out

    asyncio.run(_run())


def test_hh_client_omits_auth_header_without_token_and_respects_max_details():
    seen_headers = []
    detail_ids = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.path == "/vacancies":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": str(i), "name": f"Dev {i}", "employer": {"id": f"e{i}", "name": "Co"}}
                        for i in range(1, 5)
                    ]
                },
            )
        vid = request.url.path.rsplit("/", 1)[-1]
        detail_ids.append(vid)
        return httpx.Response(200, json={"id": vid, "name": f"Dev {vid}", "description": "<p>Python</p>"})

    async def _run():
        stats = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_hh_remote_vacancies(
                client=client,
                user_agent="LeadRadarBot/1.0 (ua@example.com)",
                access_token="",
                max_details=2,
                detail_delay_sec=0.0,
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())
    assert len(items) == 2
    assert detail_ids == ["1", "2"]
    assert stats["detail_fetched"] == 2
    assert all("authorization" not in h for h in seen_headers)


def test_hh_client_phase2_429_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/vacancies":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "301",
                            "name": "Контент-менеджер",
                            "employer": {"id": "e1", "name": "Media"},
                            "snippet": {"requirement": "Грамотность", "responsibility": "Ведение канала"},
                        }
                    ]
                },
            )
        return httpx.Response(429, text="Rate limited")

    async def _run():
        stats = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_hh_remote_vacancies(
                client=client,
                user_agent="LeadRadarBot/1.0 (ua@example.com)",
                detail_delay_sec=0.0,
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())
    assert len(items) == 1
    assert stats["detail_rate_limited"] is True
    assert stats["detail_fallbacks"] == 1
    assert "Ведение канала" in items[0].description_clean


def test_tg_jobs_429_stops_polling_subsequent_channels():
    requested_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return httpx.Response(429, text="Too many requests")

    async def _run():
        stats = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            items = await fetch_tg_job_channels(
                client=client,
                channels=["chan1", "chan2"],
                stats_out=stats,
            )
        return items, stats

    items, stats = asyncio.run(_run())
    assert items == []
    assert requested_paths == ["/s/chan1"]
    assert any("429" in e for e in stats["errors"])


def test_peek_vacancies_admin_tg_mode_and_invalid_arg(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)
    monkeypatch.setattr(settings, "VACANCY_TG_CHANNELS", "@remote_jobs")

    async def fake_tg(*args, **kwargs):
        stats_out = kwargs.get("stats_out")
        if stats_out is not None:
            stats_out.update({"raw_count": 5, "fetched_count": 1, "errors": []})
        return [
            NormalizedVacancy(
                source="tg",
                external_id="remote_jobs/99",
                content_hash="xyz",
                title="Ассистент руководителя",
                employer_name="@remote_jobs",
                salary_from=50000,
                salary_to=None,
                currency="RUR",
                url="https://t.me/remote_jobs/99",
                categories=["assistant"],
            )
        ]

    monkeypatch.setattr("src.vacancies.router.fetch_tg_job_channels", fake_tg)

    async def _run():
        admin = _make_user(1001, username="admin")

        msg_bad = _make_message(admin)
        await handle_peek_vacancies(msg_bad, _cmd("peek_vacancies", "invalid"))
        assert "Использование" in msg_bad.answer.await_args.args[0]

        msg_tg = _make_message(admin)
        await handle_peek_vacancies(msg_tg, _cmd("peek_vacancies", "tg"))
        out = msg_tg.answer.await_args.args[0]
        assert "TG: raw 5 → fetched 1" in out
        assert "от 50 000 ₽" in out
        assert "#assistant" in out
        assert "HH:" not in out

    asyncio.run(_run())
