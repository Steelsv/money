from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from src.config import settings
from src.vacancies.models import NormalizedVacancy, compute_vacancy_content_hash
from src.vacancies.router import (
    VacSettingsCB,
    handle_peek_vacancies,
    handle_vac_settings_callback,
    handle_vac_status,
)
from src.vacancies.sources.habr_career import HABR_CAREER_RSS_URL, fetch_habr_remote_vacancies
from src.vacancies.storage import InMemoryVacancyStorage, set_vacancy_storage
from src.vacancies.worker import VACANCY_STATS, run_vacancy_ingest_cycle


def _make_user(uid: int, username: str = "tester", full_name: str = "Test User"):
    return SimpleNamespace(id=uid, username=username, full_name=full_name, first_name=full_name, last_name=None)


def _make_message(from_user, bot=None):
    return SimpleNamespace(
        from_user=from_user,
        bot=bot,
        answer=AsyncMock(),
        edit_text=AsyncMock(),
        text="",
    )


def _make_callback(from_user, message=None, bot=None):
    msg = message if message is not None else _make_message(from_user, bot=bot)
    return SimpleNamespace(
        from_user=from_user,
        message=msg,
        bot=bot,
        answer=AsyncMock(),
    )


def _cmd(args: str = ""):
    return SimpleNamespace(args=args)


HABR_RSS_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Хабр Карьера — Вакансии</title>
    <link>https://career.habr.com/vacancies</link>
    <item>
      <title>Python Backend Developer (Remote)</title>
      <link>https://career.habr.com/vacancies/1000123456</link>
      <guid>https://career.habr.com/vacancies/1000123456</guid>
      <author>CloudTech LLC</author>
      <pubDate>Mon, 08 Dec 2026 10:00:00 +0000</pubDate>
      <description><![CDATA[<p>Удалённая разработка на <b>Python</b> и FastAPI. Зарплата от 180 000 до 240 000 ₽ на руки. Строго без звонков и продаж.</p>]]></description>
    </item>
    <item>
      <title>Оператор чата без звонков (Супер-доход)</title>
      <link>https://career.habr.com/vacancies/1000999999</link>
      <guid>https://career.habr.com/vacancies/1000999999</guid>
      <author>ShadyCall</author>
      <pubDate>Mon, 08 Dec 2026 09:30:00 +0000</pubDate>
      <description><![CDATA[<p>Требуются исходящие звонки по холодной базе клиентов, телефонные переговоры в IP-телефонии и выполнение плана продаж. ЗП 90 000 ₽.</p>]]></description>
    </item>
    <item>
      <title>Специалист техподдержки в чате</title>
      <link>https://career.habr.com/vacancies/1000777777</link>
      <guid>https://career.habr.com/vacancies/1000777777</guid>
      <author>GoodSupport</author>
      <pubDate>Mon, 08 Dec 2026 08:00:00 +0000</pubDate>
      <description><![CDATA[<p>Удалённая поддержка пользователей в чате. ЗП 65 000 ₽. Без звонков и без продаж.</p>]]></description>
    </item>
  </channel>
</rss>
"""


# 1. fetch_habr_remote_vacancies: XML parsing, external_id, salary, categories, known_external_ids, HTTP 500
def test_fetch_habr_remote_vacancies_parsing_and_known_ids():
    seen_urls = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, text=HABR_RSS_FIXTURE)

    async def _run():
        stats: dict = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            items = await fetch_habr_remote_vacancies(
                client=client,
                known_external_ids={"1000777777"},
                limit=30,
                stats_out=stats,
            )

        assert seen_urls == [HABR_CAREER_RSS_URL]
        assert stats["raw_count"] == 3
        assert stats["skipped_known"] == 1
        assert stats["fetched_count"] == 2
        assert stats["errors"] == []

        first = items[0]
        assert first.source == "habr"
        assert first.external_id == "1000123456"
        assert first.title == "Python Backend Developer (Remote)"
        assert first.employer_name == "CloudTech LLC"
        assert first.salary_from == 180_000
        assert first.salary_to == 240_000
        assert first.currency == "RUR"
        assert first.work_format_ids == ["REMOTE"]
        assert first.city_or_region == "РФ / Удалённо"
        assert "it" in first.categories
        assert first.published_at == datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        assert "<p>" not in first.description_clean
        assert first.content_hash == compute_vacancy_content_hash(
            first.employer_name, first.title, first.description_clean
        )

    asyncio.run(_run())


def test_fetch_habr_remote_vacancies_handles_http_500_gracefully():
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    async def _run():
        stats: dict = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            items = await fetch_habr_remote_vacancies(client=client, stats_out=stats)
        assert items == []
        assert stats["errors"] == ["HTTP 500"]

    asyncio.run(_run())


# 2. run_vacancy_ingest_cycle: skips HH when hh_access_token is empty, processes Habr + antifraud + DM queue
def test_ingest_cycle_skips_hh_without_token_and_enqueues_clean_habr():
    seen_hosts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "career.habr.com":
            return httpx.Response(200, text=HABR_RSS_FIXTURE)
        if request.url.host in ("www.kadrof.ru", "budu.jobs"):
            return httpx.Response(200, text="")
        return httpx.Response(403, text="Forbidden")

    async def _run():
        VACANCY_STATS["last_errors"] = []
        VACANCY_STATS["habr_raw"] = 0
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(9101, username="dev_user", access_status="approved")
        await storage.update_user_settings(9101, quiet_start_hour=None, quiet_end_hour=None)
        await storage.update_user_filter(
            9101,
            categories=["it", "support_chat"],
            no_calls=True,
            no_sales=True,
            no_experience_only=False,
            min_quality_score=0,
        )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            summary = await run_vacancy_ingest_cycle(
                storage=storage,
                client=client,
                hh_access_token="",
                tg_channels=(),
            )

        assert "api.hh.ru" not in seen_hosts
        assert "career.habr.com" in seen_hosts
        assert summary["hh_status"] == "skipped (no token)"
        assert summary["habr_raw"] == 3
        assert summary["errors"] == []
        assert VACANCY_STATS["last_errors"] == []
        assert VACANCY_STATS["hh_status"] == "skipped (no token)"
        assert VACANCY_STATS["habr_raw"] >= 3
        # 2 clean (Python + Support), 1 rejected (ShadyCall bait)
        assert summary["saved_new"] == 3
        assert summary["clean"] == 2
        assert summary["rejected"] == 1
        assert summary["enqueued"] == 2

        # Verify /vac_status displays Habr raw and hh skipped status
        set_vacancy_storage(storage)
        orig_admin = settings.ADMIN_USER_ID
        settings.ADMIN_USER_ID = 1001
        try:
            admin_msg = _make_message(_make_user(1001, username="admin"))
            await handle_vac_status(admin_msg)
            status_html = admin_msg.answer.await_args.args[0]
            assert "Habr <b>" in status_html
            assert "hh: skipped (no token)" in status_html
        finally:
            settings.ADMIN_USER_ID = orig_admin
            set_vacancy_storage(None)

    asyncio.run(_run())


# 3. /peek_vacancies habr (admin-only + antifraud badges)
def test_peek_vacancies_habr_admin_and_antifraud_badges(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)
    monkeypatch.setattr(settings, "HH_ACCESS_TOKEN", "")
    monkeypatch.setattr(settings, "VACANCY_TG_CHANNELS", "")

    async def fake_habr(*args, **kwargs):
        stats_out = kwargs.get("stats_out")
        if stats_out is not None:
            stats_out.update({"raw_count": 2, "fetched_count": 2, "errors": []})
        return [
            NormalizedVacancy(
                source="habr",
                external_id="1000123456",
                content_hash="h1",
                title="Python Backend Developer",
                employer_name="CloudTech <LLC>",
                salary_from=180_000,
                salary_to=240_000,
                currency="RUR",
                url="https://career.habr.com/vacancies/1000123456",
                description_clean="Удалённая разработка на Python, без звонков и продаж.",
                work_format_ids=["REMOTE"],
                categories=["it"],
            ),
            NormalizedVacancy(
                source="habr",
                external_id="1000999999",
                content_hash="h2",
                title="Оператор чата без звонков",
                employer_name="ShadyCall",
                salary_from=90_000,
                currency="RUR",
                url="https://career.habr.com/vacancies/1000999999",
                description_clean="Исходящие звонки по холодной базе клиентов, IP-телефония и выполнение плана продаж.",
                work_format_ids=["REMOTE"],
                categories=["support_chat"],
            ),
        ]

    monkeypatch.setattr("src.vacancies.router.fetch_habr_remote_vacancies", fake_habr)

    async def _run():
        # Non-admin blocked
        non_admin_msg = _make_message(_make_user(2222, username="guest"))
        await handle_peek_vacancies(non_admin_msg, _cmd("habr"))
        assert non_admin_msg.answer.await_count == 0

        # Admin gets Habr cards + antifraud summary and badges
        admin_msg = _make_message(_make_user(1001, username="admin"))
        await handle_peek_vacancies(admin_msg, _cmd("habr"))
        assert admin_msg.answer.await_count == 1
        out = admin_msg.answer.await_args.args[0]
        assert "Habr: raw 2 → fetched 2" in out
        assert "[Habr] Python Backend Developer" in out
        assert "CloudTech &lt;LLC&gt;" in out
        assert "✅ clean 1" in out
        assert "🚫 rejected 1" in out
        assert "🛡 ✅ clean" in out
        assert "🛡 🚫 rejected" in out

    asyncio.run(_run())


# 4. VacSettingsCB(action="preview") in /jobs: only clean matching vacancies, excludes rejected & mismatched
def test_jobs_preview_callback_filters_clean_matching_vacancies(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

    async def _run():
        await storage.upsert_user(8501, username="preview_user", access_status="approved")
        await storage.update_user_filter(
            8501,
            categories=["it"],
            min_salary_rub=100_000,
            no_calls=True,
            no_sales=True,
            include_no_salary=False,
            no_experience_only=False,
            min_quality_score=0,
        )

        vacancies = [
            # Matches: clean, IT, >= 100k, no calls
            NormalizedVacancy(
                source="habr",
                external_id="p1",
                content_hash="c1",
                title="Senior Python Dev <Remote>",
                employer_name="GoodCorp",
                salary_from=180_000,
                salary_to=220_000,
                url="https://career.habr.com/vacancies/1",
                work_format_ids=["REMOTE"],
                categories=["it"],
                bait_verdict="clean",
            ),
            # Rejected by antifraud -> must NOT appear
            NormalizedVacancy(
                source="habr",
                external_id="p2",
                content_hash="c2",
                title="Fake Bait IT",
                employer_name="BadCorp",
                salary_from=200_000,
                url="https://career.habr.com/vacancies/2",
                work_format_ids=["REMOTE"],
                categories=["it"],
                bait_verdict="rejected",
            ),
            # Salary too low -> must NOT appear
            NormalizedVacancy(
                source="tg",
                external_id="p3",
                content_hash="c3",
                title="Junior Python Low Salary",
                employer_name="@jobs",
                salary_from=50_000,
                salary_to=70_000,
                url="https://t.me/jobs/3",
                work_format_ids=["REMOTE"],
                categories=["it"],
                bait_verdict="clean",
            ),
            # Has calls -> must NOT appear
            NormalizedVacancy(
                source="habr",
                external_id="p4",
                content_hash="c4",
                title="IT Support with Calls",
                employer_name="CallTech",
                salary_from=150_000,
                url="https://career.habr.com/vacancies/4",
                work_format_ids=["REMOTE"],
                categories=["it"],
                has_calls=True,
                bait_verdict="clean",
            ),
        ]
        await storage.save_vacancies_returning(vacancies)

        cb = _make_callback(_make_user(8501, username="preview_user"))
        await handle_vac_settings_callback(cb, VacSettingsCB(action="preview"))

        assert cb.message.answer.await_count == 0
        assert cb.message.edit_text.await_count == 1
        out = cb.message.edit_text.await_args.args[0]
        assert "Senior Python Dev &lt;Remote&gt;" in out
        assert "180 000–220 000 ₽" in out
        assert 'href="https://career.habr.com/vacancies/1"' in out
        assert "Fake Bait IT" not in out
        assert "Junior Python Low Salary" not in out
        assert "IT Support with Calls" not in out
        preview_kb = cb.message.edit_text.await_args.kwargs["reply_markup"]
        assert preview_kb.inline_keyboard[0][0].text == "‹ Главное меню"
        assert preview_kb.inline_keyboard[0][0].icon_custom_emoji_id is None
        assert cb.answer.await_count == 1

        # Empty match case (raise min_salary_rub above all vacancies)
        await storage.update_user_filter(8501, min_salary_rub=500_000)
        cb_empty = _make_callback(_make_user(8501, username="preview_user"))
        await handle_vac_settings_callback(cb_empty, VacSettingsCB(action="preview"))
        assert cb_empty.message.answer.await_count == 0
        assert cb_empty.message.edit_text.await_count == 1
        empty_out = cb_empty.message.edit_text.await_args.args[0]
        assert "подходящих чистых вакансий пока нет" in empty_out

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)
