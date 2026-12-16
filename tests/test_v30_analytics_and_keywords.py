import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from src.config import settings
from src.vacancies.antifraud import LLM_DAILY_QUOTA, evaluate_vacancy_antifraud
from src.vacancies.matcher import match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy
from src.vacancies.quality import QualityAssessment
from src.vacancies.router import (
    _JOBS_PENDING_INPUT,
    VacAdminPanelCB,
    VacSettingsCB,
    handle_admin_panel_callback,
    handle_jobs_keywords_input,
    handle_vac_settings_callback,
)
from src.vacancies.storage import InMemoryVacancyStorage, set_vacancy_storage


def _make_user(user_id: int, username: str = "u"):
    return SimpleNamespace(id=user_id, username=username, full_name=f"User {user_id}")


def _make_callback(user_id: int, username: str = "u"):
    msg = SimpleNamespace(
        edit_text=AsyncMock(),
        answer=AsyncMock(),
    )
    return SimpleNamespace(
        from_user=_make_user(user_id, username),
        message=msg,
        bot=SimpleNamespace(),
        answer=AsyncMock(),
    )


def _make_message(user_id: int, text: str, username: str = "u"):
    return SimpleNamespace(
        from_user=_make_user(user_id, username),
        text=text,
        answer=AsyncMock(),
    )


def test_clean_llm_threshold_35_vs_34(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        llm_calls = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal llm_calls
            llm_calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "is_real_remote": True,
                                        "requires_voice_calls": False,
                                        "requires_sales": False,
                                        "is_courier_or_field": False,
                                        "is_bait_and_switch": False,
                                        "short_reason": "clean chat support",
                                        "no_experience_ok": True,
                                        "requires_portfolio": False,
                                        "quality_bonus": 5,
                                        "one_line_summary": "Удалённый оператор чата поддержки без опыта.",
                                    }
                                )
                            },
                        }
                    ]
                },
            )

        vac_34 = NormalizedVacancy(
            source="tg",
            external_id="q34",
            content_hash="ch-q34",
            title="Оператор чата поддержки",
            description_clean="Работа только в чате без звонков и продаж, удалённо.",
            work_format_ids=["REMOTE"],
            categories=["support_chat"],
        )
        vac_35 = NormalizedVacancy(
            source="tg",
            external_id="q35",
            content_hash="ch-q35",
            title="Оператор чата поддержки",
            description_clean="Работа только в чате без звонков и продаж, удалённо.",
            work_format_ids=["REMOTE"],
            categories=["support_chat"],
        )

        prev_cnt = LLM_DAILY_QUOTA._count
        LLM_DAILY_QUOTA._count = 0
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
                # quality_score == 34 -> must NOT call LLM
                with patch(
                    "src.vacancies.quality.assess_vacancy_quality",
                    return_value=QualityAssessment(
                        experience_level="no_exp",
                        no_experience_ok=True,
                        requires_portfolio=False,
                        quality_score=34,
                        quality_highlights=[],
                        summary_clean="ok",
                    ),
                ):
                    res_34 = await evaluate_vacancy_antifraud(
                        vacancy=vac_34,
                        storage=storage,
                        client=client,
                        llm_api_key="test-key",
                        llm_base_url="https://api.groq.com/openai/v1",
                        llm_model="openai/gpt-oss-120b",
                        use_llm=True,
                    )
                assert res_34.bait_verdict == "clean"
                assert res_34.llm_checked is False
                assert llm_calls == 0

                # quality_score == 35 -> MUST call LLM
                with patch(
                    "src.vacancies.quality.assess_vacancy_quality",
                    return_value=QualityAssessment(
                        experience_level="no_exp",
                        no_experience_ok=True,
                        requires_portfolio=False,
                        quality_score=35,
                        quality_highlights=[],
                        summary_clean="ok",
                    ),
                ):
                    res_35 = await evaluate_vacancy_antifraud(
                        vacancy=vac_35,
                        storage=storage,
                        client=client,
                        llm_api_key="test-key",
                        llm_base_url="https://api.groq.com/openai/v1",
                        llm_model="openai/gpt-oss-120b",
                        use_llm=True,
                    )
                assert res_35.bait_verdict == "clean"
                assert res_35.llm_checked is True
                assert llm_calls == 1
        finally:
            LLM_DAILY_QUOTA._count = prev_cnt

    asyncio.run(_run())


def test_source_analytics_7d_and_admin_acl(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(5001, username="u5001", access_status="approved")

        v_habr = NormalizedVacancy(
            source="habr",
            external_id="h1",
            content_hash="ch-h1",
            title="Саппорт в чат",
            bait_verdict="clean",
            llm_checked=True,
        )
        v_tg_rej = NormalizedVacancy(
            source="tg",
            external_id="t1",
            content_hash="ch-t1",
            title="Подборка вакансий",
            bait_verdict="rejected",
            llm_checked=False,
        )
        v_kadrof = NormalizedVacancy(
            source="kadrof",
            external_id="k1",
            content_hash="ch-k1",
            title="Модератор чата",
            bait_verdict="clean",
            llm_checked=False,
        )
        saved = await storage.save_vacancies_returning([v_habr, v_tg_rej, v_kadrof])
        habr_id = next(vid for vid, v in saved if v.source == "habr")
        await storage.enqueue_deliveries([(5001, habr_id)])
        pending_deliv = await storage.fetch_pending_deliveries(limit=10)
        await storage.mark_delivery_sent(pending_deliv[0].delivery_id)

        await storage.save_fl_seen_hashes(
            {"u1", "u2", "u3"},
            sources_by_hash={"u1": "kwork", "u2": "reddit", "u3": "tg_freelance"},
        )
        await storage.save_fl_content_hashes(
            {"c1", "c2"},
            sources_by_hash={"c1": "kwork", "c2": "tg_freelance"},
        )
        now = datetime.now(timezone.utc)
        await storage.enqueue_pending_teaser("th1", '{"text":"x"}', now + timedelta(minutes=5))
        await storage.enqueue_pending_teaser("th2", '{"text":"y"}', now - timedelta(minutes=5))
        await storage.mark_pending_teaser_sent(2)

        stats = await storage.get_source_analytics_7d(days=7)
        assert stats["vacancies"]["habr"] == {
            "total": 1,
            "clean": 1,
            "rejected": 0,
            "llm_checked": 1,
            "delivered": 1,
        }
        assert stats["vacancies"]["tg"]["rejected"] == 1
        assert stats["vacancies"]["kadrof"]["clean"] == 1
        assert stats["freelance"]["seen_by_source"]["kwork"] == 1
        assert stats["freelance"]["seen_by_source"]["reddit"] == 1
        assert stats["freelance"]["seen_by_source"]["tg_freelance"] == 1
        assert stats["freelance"]["content_hashes_7d"] == 2
        assert stats["freelance"]["teasers"] == {"pending": 1, "sent": 1, "failed": 0}

        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "ADMIN_USER_ID", 9999)
        try:
            # Non-admin denied
            cb_non_admin = _make_callback(5001, "regular")
            await handle_admin_panel_callback(cb_non_admin, VacAdminPanelCB(action="analytics_7d"))
            cb_non_admin.answer.assert_awaited_once()
            assert "Нет доступа" in cb_non_admin.answer.await_args.args[0]
            assert cb_non_admin.message.edit_text.await_count == 0

            # Admin gets analytics screen via edit_text without custom emoji
            cb_admin = _make_callback(9999, "admin")
            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="analytics_7d"))
            cb_admin.message.edit_text.assert_awaited_once()
            rendered = cb_admin.message.edit_text.await_args.args[0]
            kb = cb_admin.message.edit_text.await_args.kwargs["reply_markup"]
            assert "Аналитика конверсии (7 дней)" in rendered
            assert "habr" in rendered and "kadrof" in rendered and "budu" in rendered
            assert "kwork: <b>1</b>" in rendered
            assert "pending <b>1</b> / sent <b>1</b> / failed <b>0</b>" in rendered
            assert "<tg-emoji" not in rendered
            btn_texts = [b.text for row in kb.inline_keyboard for b in row]
            assert any("Обновить" in t for t in btn_texts)
            assert any("Назад" in t for t in btn_texts)
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


def test_jobs_keywords_ui_set_merge_clear_cancel_and_matcher(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(7001, username="jobber", access_status="approved")
        await storage.ensure_default_filter(7001)
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

        try:
            # 1. Click "Стоп-слова: задать"
            cb_ask = _make_callback(7001, "jobber")
            await handle_vac_settings_callback(cb_ask, VacSettingsCB(action="ask_kw", value="exclude"))
            assert 7001 in _JOBS_PENDING_INPUT
            assert _JOBS_PENDING_INPUT[7001]["mode"] == "exclude"
            cb_ask.message.edit_text.assert_awaited_once()

            # 2. Send stop-words with mixed case & duplicates
            msg1 = _make_message(7001, "Банк, Микрозайм, банк,  Ёжик ", "jobber")
            await handle_jobs_keywords_input(msg1)
            assert 7001 not in _JOBS_PENDING_INPUT
            uf = await storage.get_user_filter(7001)
            assert uf.exclude_keywords == ["банк", "микрозайм", "ежик"]

            # 3. Verify matcher actually blocks a vacancy matching exclude_keywords
            user = await storage.get_user(7001)
            vac_bank = NormalizedVacancy(
                source="tg",
                external_id="b1",
                content_hash="ch-b1",
                title="Оператор чата поддержки в Банк",
                description_clean="Работа только в чате без опыта и звонков.",
                work_format_ids=["REMOTE"],
                categories=["support_chat"],
                bait_verdict="clean",
                no_experience_ok=True,
                quality_score=60,
            )
            assert match_vacancy_for_user(vac_bank, user, uf) is False

            # 4. Merge additional stop-word without wiping existing ones
            cb_ask2 = _make_callback(7001, "jobber")
            await handle_vac_settings_callback(cb_ask2, VacSettingsCB(action="ask_kw", value="exclude"))
            msg2 = _make_message(7001, "обзвон, банк", "jobber")
            await handle_jobs_keywords_input(msg2)
            uf = await storage.get_user_filter(7001)
            assert uf.exclude_keywords == ["банк", "микрозайм", "ежик", "обзвон"]

            # 5. Cancel exits pending state cleanly without breaking other callbacks
            cb_ask3 = _make_callback(7001, "jobber")
            await handle_vac_settings_callback(cb_ask3, VacSettingsCB(action="ask_kw", value="exclude"))
            assert 7001 in _JOBS_PENDING_INPUT
            cb_cancel = _make_callback(7001, "jobber")
            await handle_vac_settings_callback(cb_cancel, VacSettingsCB(action="menu", value="kw"))
            assert 7001 not in _JOBS_PENDING_INPUT

            # 6. Clear stop-words via button -> vacancy now matches
            cb_clear = _make_callback(7001, "jobber")
            await handle_vac_settings_callback(cb_clear, VacSettingsCB(action="clear_kw", value="exclude"))
            uf_cleared = await storage.get_user_filter(7001)
            assert uf_cleared.exclude_keywords == []
            assert match_vacancy_for_user(vac_bank, user, uf_cleared) is True
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


def test_jobs_include_keywords_ui_and_matcher(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(7002, username="incuser", access_status="approved")
        await storage.ensure_default_filter(7002)
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

        try:
            cb_ask = _make_callback(7002, "incuser")
            await handle_vac_settings_callback(cb_ask, VacSettingsCB(action="ask_kw", value="include"))
            msg = _make_message(7002, "Notion, Figma, notion", "incuser")
            await handle_jobs_keywords_input(msg)
            uf = await storage.get_user_filter(7002)
            assert uf.include_keywords == ["notion", "figma"]

            user = await storage.get_user(7002)
            vac_notion = NormalizedVacancy(
                source="tg",
                external_id="n1",
                content_hash="ch-n1",
                title="Помощник по базам знаний Notion",
                description_clean="Удалённая работа без опыта, ведение страниц в Notion.",
                work_format_ids=["REMOTE"],
                categories=["other"],
                bait_verdict="clean",
                no_experience_ok=True,
                quality_score=55,
            )
            assert match_vacancy_for_user(vac_notion, user, uf) is True

            cb_clear = _make_callback(7002, "incuser")
            await handle_vac_settings_callback(cb_clear, VacSettingsCB(action="clear_kw", value="include"))
            uf_cleared = await storage.get_user_filter(7002)
            assert uf_cleared.include_keywords == []
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())
