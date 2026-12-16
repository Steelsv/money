from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.bot import handle_start
from src.config import settings
from src.vacancies.dispatcher import (
    build_daily_digest_text,
    dispatch_pending_deliveries,
)
from src.vacancies.models import NormalizedVacancy
from src.vacancies.router import (
    VacSettingsCB,
    _build_settings_main_keyboard,
    handle_vac_settings_callback,
)
from src.vacancies.storage import (
    InMemoryVacancyStorage,
    set_vacancy_storage,
)
from src.vacancies.worker import run_daily_digest_cycle


def _make_vac(
    ext_id: str,
    *,
    quality_score: int = 70,
    llm_checked: bool = True,
    bait_verdict: str = "clean",
    categories: list[str] | None = None,
) -> NormalizedVacancy:
    return NormalizedVacancy(
        source="habr",
        external_id=ext_id,
        content_hash=f"ch_{ext_id}",
        title=f"Оператор чат-поддержки #{ext_id}",
        employer_name="HelpDeskPro",
        salary_from=60_000,
        salary_to=75_000,
        currency="RUR",
        url=f"https://career.habr.com/vacancies/{ext_id}",
        description_clean="Удалённая работа в чате без звонков и продаж, обучение с нуля.",
        work_format_ids=["REMOTE"],
        categories=categories if categories is not None else ["support_chat"],
        bait_verdict=bait_verdict,
        quality_score=quality_score,
        llm_checked=llm_checked,
        no_experience_ok=True,
    )


def test_limit_skipped_and_upsell_once_per_utc_day(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        monkeypatch.setattr(settings, "ADMIN_USER_ID", None)
        monkeypatch.setattr(settings, "VACANCY_FREE_DAILY_LIMIT", 2)
        monkeypatch.setattr(settings, "VACANCY_PRO_PRICE_XTR", 100)
        monkeypatch.setattr(settings, "VACANCY_PRO_DAYS", 30)
        monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", True)

        await storage.upsert_user(telegram_id=301, username="free_user", access_status="approved")
        await storage.update_user_settings(301, quiet_start_hour=None, quiet_end_hour=None)

        saved = await storage.save_vacancies_returning([_make_vac(f"u{i}") for i in range(4)])
        await storage.enqueue_deliveries([(301, vid) for vid, _ in saved])

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        day1 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        stats1 = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            limit=50,
            now_utc=day1,
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )

        # 2 vacancies sent + 2 marked skipped_limit + 1 upsell message = 3 send_message calls
        assert stats1["sent"] == 2
        assert stats1["limit_deferred"] == 2
        assert bot_mock.send_message.await_count == 3

        upsell_call = bot_mock.send_message.await_args_list[2].kwargs
        assert "Дневной лимит (2) исчерпан" in upsell_call["text"]
        assert "<tg-emoji" not in upsell_call["text"]
        kb = upsell_call["reply_markup"]
        assert kb.inline_keyboard[0][0].callback_data == VacSettingsCB(action="buy_pro").pack()
        assert kb.inline_keyboard[0][0].icon_custom_emoji_id is None

        # Pending queue is now empty (remaining 2 are skipped_limit, not pending)
        assert await storage.fetch_pending_deliveries(limit=50) == []
        skipped_records = [
            rec for rec in storage._deliveries.values() if rec["status"] == "skipped_limit"
        ]
        assert len(skipped_records) == 2

        # Enqueue another vacancy same UTC day -> skipped_limit, NO second upsell
        saved_more = await storage.save_vacancies_returning([_make_vac("u_extra")])
        await storage.enqueue_deliveries([(301, saved_more[0][0])])
        stats2 = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            limit=50,
            now_utc=day1 + timedelta(hours=2),
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )
        assert stats2["sent"] == 0
        assert stats2["limit_deferred"] == 1
        assert bot_mock.send_message.await_count == 3  # no duplicate upsell!

    asyncio.run(_run())


def test_start_jobs_deeplink_routes_to_jobs_and_plain_start_unchanged(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

        jobs_spy = AsyncMock()
        monkeypatch.setattr("src.vacancies.router.handle_jobs", jobs_spy)

        msg_jobs = SimpleNamespace(
            from_user=SimpleNamespace(id=401, username="tester", first_name="Test", language_code="ru"),
            answer=AsyncMock(),
        )
        await handle_start(msg_jobs, SimpleNamespace(args="jobs"))
        jobs_spy.assert_awaited_once_with(msg_jobs)
        msg_jobs.answer.assert_not_awaited()

        # Plain /start without args does NOT route to handle_jobs
        jobs_spy.reset_mock()
        msg_plain = SimpleNamespace(
            from_user=SimpleNamespace(id=401, username="tester", first_name="Test", language_code="ru"),
            answer=AsyncMock(),
        )
        await handle_start(msg_plain, SimpleNamespace(args=None))
        jobs_spy.assert_not_awaited()
        assert msg_plain.answer.await_count == 1

    asyncio.run(_run())


def test_daily_digest_top5_dedup_and_toggle(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
        monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", True)

        # User 501: digest enabled (default)
        await storage.upsert_user(telegram_id=501, username="u_on", access_status="approved")
        await storage.ensure_default_filter(501)

        # User 502: digest disabled
        await storage.upsert_user(telegram_id=502, username="u_off", access_status="approved")
        await storage.ensure_default_filter(502)
        await storage.update_user_settings(502, digest_enabled=False)

        now_digest = datetime(2026, 12, 16, 15, 5, tzinfo=timezone.utc)
        # 6 clean+llm vacancies (scores 90, 85, 80, 75, 70, 65) + 1 unverified + 1 suspect
        vacs = [
            _make_vac("d1", quality_score=90, llm_checked=True),
            _make_vac("d2", quality_score=85, llm_checked=True),
            _make_vac("d3", quality_score=80, llm_checked=True),
            _make_vac("d4", quality_score=75, llm_checked=True),
            _make_vac("d5", quality_score=70, llm_checked=True),
            _make_vac("d6", quality_score=65, llm_checked=True),
            _make_vac("d_nollm", quality_score=99, llm_checked=False),
            _make_vac("d_susp", quality_score=95, llm_checked=True, bait_verdict="suspect"),
        ]
        saved = await storage.save_vacancies_returning(vacs)
        # Stamp created_at within 24h window relative to now_digest
        for vid, _ in saved:
            vac_obj, _ = storage._vacancies_by_id[vid]
            storage._vacancies_by_id[vid] = (vac_obj, now_digest - timedelta(hours=2))

        bot_mock = SimpleNamespace(send_message=AsyncMock())

        # Before 15:00 UTC -> nothing sent
        early_stats = await run_daily_digest_cycle(
            bot_mock, storage, now_utc=datetime(2026, 12, 16, 14, 59, tzinfo=timezone.utc)
        )
        assert early_stats["sent"] == 0
        assert bot_mock.send_message.await_count == 0

        # At 15:05 UTC -> sent only to user 501 with top 5 (d1..d5, NOT d6, NOT d_nollm, NOT d_susp)
        stats = await run_daily_digest_cycle(bot_mock, storage, now_utc=now_digest)
        assert stats["sent"] == 1
        assert stats["skipped_disabled"] == 1
        assert bot_mock.send_message.await_count == 1

        sent_kwargs = bot_mock.send_message.await_args.kwargs
        assert sent_kwargs["chat_id"] == 501
        digest_text = sent_kwargs["text"]
        assert "<tg-emoji" not in digest_text
        for ext in ("#d1", "#d2", "#d3", "#d4", "#d5"):
            assert ext in digest_text
        assert "#d6" not in digest_text
        assert "#d_nollm" not in digest_text
        assert "#d_susp" not in digest_text

        # Second run same UTC day -> no duplicate
        stats_repeat = await run_daily_digest_cycle(
            bot_mock, storage, now_utc=now_digest + timedelta(minutes=30)
        )
        assert stats_repeat["sent"] == 0
        assert stats_repeat["skipped_already_sent"] == 1
        assert bot_mock.send_message.await_count == 1

        # Toggle digest via /jobs callback
        msg_cb = SimpleNamespace(edit_text=AsyncMock())
        cb = SimpleNamespace(
            from_user=SimpleNamespace(id=501, username="u_on"),
            message=msg_cb,
            answer=AsyncMock(),
        )
        await handle_vac_settings_callback(cb, VacSettingsCB(action="toggle", value="digest"))
        u501 = await storage.get_user(501)
        assert u501 is not None
        assert u501.digest_enabled is False
        kb_after = _build_settings_main_keyboard(u501)
        assert any("Дайджест (18:00 МСК): Выкл" in b.text for row in kb_after.inline_keyboard for b in row)

    asyncio.run(_run())


def test_schema_sql_contains_v32_idempotent_columns():
    schema_text = Path("src/vacancies/schema.sql").read_text(encoding="utf-8")
    assert "ALTER TABLE vac_users ADD COLUMN IF NOT EXISTS last_limit_notice_day DATE;" in schema_text
    assert "ALTER TABLE vac_users ADD COLUMN IF NOT EXISTS digest_enabled BOOLEAN NOT NULL DEFAULT TRUE;" in schema_text
    assert "ALTER TABLE vac_users ADD COLUMN IF NOT EXISTS last_digest_day DATE;" in schema_text
    digest_sample = build_daily_digest_text([_make_vac("x1", quality_score=88)])
    assert "Топ вакансий за 24 часа" in digest_sample
    assert "<tg-emoji" not in digest_sample
