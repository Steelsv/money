import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from src.config import settings
from src.vacancies.antifraud import (
    LLM_DAILY_QUOTA,
    LLMDailyQuota,
    _extract_json_object,
    evaluate_vacancy_antifraud,
)
from src.vacancies.dispatcher import build_vacancy_dm_text
from src.vacancies.matcher import match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy, compute_vacancy_content_hash
from src.vacancies.quality import (
    assess_experience_and_portfolio,
    assess_vacancy_quality,
    build_clean_summary,
)
from src.vacancies.router import (
    VacSettingsCB,
    handle_vac_purge_old,
    handle_vac_settings_callback,
)
from src.vacancies.storage import (
    InMemoryVacancyStorage,
    VacUser,
    VacUserFilter,
    set_vacancy_storage,
)


def _make_vac(**overrides) -> NormalizedVacancy:
    defaults = dict(
        source="hh",
        external_id="v2_1",
        content_hash=compute_vacancy_content_hash("Acme", "Оператор чата", "Поддержка в чате"),
        title="Оператор чат-поддержки",
        employer_id="emp_42",
        employer_name="Acme SaaS",
        salary_from=55_000,
        salary_to=65_000,
        currency="RUR",
        city_or_region="РФ / Удалённо",
        url="https://hh.ru/vacancy/v2_1",
        description_clean=(
            "Рассмотрим без опыта работы, проводим оплачиваемое обучение с нуля с наставником. "
            "Официальное оформление по ТК РФ, фиксированный оклад. График 5/2, полностью удалённо. "
            "Работа только в письменном чате, без звонков и без продаж. Портфолио не требуется."
        ),
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
        bait_score=0,
        bait_verdict="clean",
        bait_reasons=[],
    )
    defaults.update(overrides)
    return NormalizedVacancy(**defaults)


# 1. Schema idempotency & config
def test_schema_contains_v2_columns_and_idempotent_alter_statements():
    sql = (Path(__file__).resolve().parent.parent / "src" / "vacancies" / "schema.sql").read_text(
        encoding="utf-8"
    )
    for col in (
        "no_experience_only",
        "min_quality_score",
        "experience_level",
        "no_experience_ok",
        "requires_portfolio",
        "quality_score",
        "quality_highlights",
        "summary_clean",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {col}" in sql
    assert settings.LLM_MAX_CALLS_PER_DAY >= 1


# 2. Experience & portfolio detection
def test_experience_and_portfolio_detection_rules():
    # Clean no_exp + explicit no portfolio
    lvl, ok, port, exp_no_port = assess_experience_and_portfolio(
        "Оператор чата",
        "Рассмотрим без опыта работы, обучим с нуля. Портфолио не требуется.",
    )
    assert (lvl, ok, port, exp_no_port) == ("no_exp", True, False, True)

    # No exp, but requires portfolio
    lvl, ok, port, exp_no_port = assess_experience_and_portfolio(
        "Начинающий дизайнер",
        "Можно без опыта, но обязательно прикрепите ссылку на портфолио Behance.",
    )
    assert lvl == "no_exp"
    assert ok is True
    assert port is True

    # Senior / middle+ overrides no_exp
    lvl, ok, port, _ = assess_experience_and_portfolio(
        "Senior Python разработчик",
        "Опыт работы от 3 лет, рассмотрим кандидатов с коммерческим опытом.",
    )
    assert lvl == "middle_plus"
    assert ok is False

    # Negated commercial experience should NOT trigger middle_plus
    lvl, ok, _, _ = assess_experience_and_portfolio(
        "Стажировка QA",
        "Коммерческий опыт не требуется, научим всему с нуля.",
    )
    assert lvl == "no_exp"
    assert ok is True

    # Junior without explicit no_exp
    lvl, ok, _, _ = assess_experience_and_portfolio(
        "Junior QA Engineer",
        "Тестирование веб-приложений, баг-репорты в Jira.",
    )
    assert lvl == "junior"
    assert ok is False


# 3. Quality scoring & clean summary
def test_quality_scoring_high_vs_low():
    good = _make_vac()
    qa_good = assess_vacancy_quality(good)
    assert qa_good.quality_score >= 80
    assert qa_good.no_experience_ok is True
    assert qa_good.requires_portfolio is False
    assert len(qa_good.quality_highlights) <= 4
    assert "без опыта" in qa_good.quality_highlights

    bad = _make_vac(
        employer_name="@random_channel",
        salary_from=None,
        salary_to=None,
        work_format_ids=["UNKNOWN"],
        description_clean="Работа для всех, оплата только % без оклада.",
        bait_score=20,
    )
    qa_bad = assess_vacancy_quality(bad)
    assert qa_bad.quality_score <= 15


def test_clean_summary_strips_habr_and_tg_noise():
    habr_desc = (
        "Компания «Ромашка» ищет хорошего специалиста на вакансию «Оператор чата». "
        "Москва. Полный рабочий день. Можно удалённо. "
        "Обязанности: отвечать пользователям в письменной поддержке и вести тикеты. "
        "Условия: официальное оформление по ТК РФ, график 5/2, обучение с нуля. "
        "#удаленка #работа https://example.com/apply \u2800 🔥🔥🔥"
    )
    summary = build_clean_summary("Оператор чата", habr_desc, "Ромашка")
    assert "ищет хорошего специалиста" not in summary
    assert "Полный рабочий день" not in summary
    assert "#удаленка" not in summary
    assert "https://example.com" not in summary
    assert "\u2800" not in summary
    assert "Обязанности" in summary
    assert len(summary) <= 240


# 4. Reasoning JSON extraction & LLM daily quota
def test_extract_json_object_from_reasoning_prose():
    raw = (
        "Let me analyze this vacancy carefully...\n"
        "```json\n"
        '{"is_real_remote": true, "requires_voice_calls": false, "requires_sales": false, '
        '"is_courier_or_field": false, "is_bait_and_switch": false, "short_reason": "ок", '
        '"no_experience_ok": true, "requires_portfolio": false, "quality_bonus": 10, '
        '"one_line_summary": "Удалённая поддержка клиентов в чате с обучением и окладом."}\n'
        "```\nDone."
    )
    obj = _extract_json_object(raw)
    assert obj is not None
    assert obj["is_real_remote"] is True
    assert obj["quality_bonus"] == 10


def test_llm_daily_quota_and_utc_day_reset():
    q = LLMDailyQuota()
    d1 = datetime(2026, 12, 8, 23, 59, tzinfo=timezone.utc)
    d2 = datetime(2026, 12, 9, 0, 1, tzinfo=timezone.utc)

    assert q.can_consume(2, d1) is True
    q.consume(d1)
    q.consume(d1)
    assert q.can_consume(2, d1) is False
    # Next UTC day resets quota
    assert q.can_consume(2, d2) is True
    assert q.current_count(d2) == 0


def test_hybrid_llm_checks_clean_no_exp_and_falls_back_on_429():
    LLM_DAILY_QUOTA.reset()
    calls = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"is_real_remote": true, "requires_voice_calls": false, '
                                '"requires_sales": false, "is_courier_or_field": false, '
                                '"is_bait_and_switch": false, "short_reason": "чисто", '
                                '"no_experience_ok": true, "requires_portfolio": true, '
                                '"quality_bonus": 5, '
                                '"one_line_summary": "Чат-поддержка без звонков с наставником и ТК РФ."}'
                            )
                        }
                    }
                ]
            },
        )

    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Rate limited")

    async def _run():
        v1 = _make_vac()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as c1:
            res1 = await evaluate_vacancy_antifraud(
                v1,
                client=c1,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="openai/gpt-oss-120b",
                use_llm=True,
                max_llm_calls_per_day=10,
            )
        assert res1.llm_checked is True
        assert v1.requires_portfolio is True
        assert v1.summary_clean == "Чат-поддержка без звонков с наставником и ТК РФ."

        v2 = _make_vac(external_id="v2_2")
        async with httpx.AsyncClient(transport=httpx.MockTransport(err_handler)) as c2:
            res2 = await evaluate_vacancy_antifraud(
                v2,
                client=c2,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="openai/gpt-oss-120b",
                use_llm=True,
                max_llm_calls_per_day=10,
            )
        assert res2.llm_checked is False
        assert v2.no_experience_ok is True
        assert v2.quality_score >= 80
        assert len(v2.summary_clean) > 20

    asyncio.run(_run())
    assert len(calls) == 1
    LLM_DAILY_QUOTA.reset()


# 5. Matcher v2.0 gates
def test_matcher_no_experience_only_and_min_quality_score():
    user = VacUser(telegram_id=10, access_status="approved", is_active=True)
    f_no_exp = VacUserFilter(user_id=10, no_experience_only=True, min_quality_score=65)

    v_ok = _make_vac(no_experience_ok=True, requires_portfolio=False, quality_score=75)
    v_port = _make_vac(no_experience_ok=True, requires_portfolio=True, quality_score=80)
    v_low_q = _make_vac(no_experience_ok=True, requires_portfolio=False, quality_score=50)
    v_senior = _make_vac(
        no_experience_ok=False,
        experience_level="middle_plus",
        requires_portfolio=False,
        quality_score=90,
    )

    assert match_vacancy_for_user(v_ok, user, f_no_exp) is True
    assert match_vacancy_for_user(v_port, user, f_no_exp) is False
    assert match_vacancy_for_user(v_low_q, user, f_no_exp) is False
    assert match_vacancy_for_user(v_senior, user, f_no_exp) is False


# 6. Redesigned v2.2 DM card (compact alert + expanded <blockquote expandable>)
def test_dm_card_blockquote_and_quality_badge():
    v = _make_vac(
        no_experience_ok=True,
        requires_portfolio=False,
        quality_score=85,
        quality_highlights=["без опыта", "обучение с нуля"],
        description_clean="Ответы в чате без звонков, официальное оформление <OK>.",
        summary_clean="Ответы в чате без звонков, официальное оформление <OK>.",
    )
    compact = build_vacancy_dm_text(v, expanded=False)
    assert "<b>Новая вакансия</b>" in compact
    assert "Топ-предложение (85/100)" in compact
    assert "Без опыта" in compact

    expanded = build_vacancy_dm_text(v, expanded=True)
    assert "<blockquote expandable>Ответы в чате без звонков, официальное оформление &lt;OK&gt;.</blockquote>" in expanded
    assert "<b>Условия и проверка:</b>" in expanded
    assert "без звонков" in expanded


# 7. Router quality menu, no_experience_only toggle & /vac_purge_old
def test_router_v2_callbacks_and_purge_preserves_users_filters_blocklist(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
        monkeypatch.setattr(settings, "ADMIN_USER_ID", 999)

        await storage.upsert_user(999, username="admin", role="admin", access_status="approved")
        await storage.ensure_default_filter(999)
        await storage.add_blocklist_rule("employer_id", "bad_emp", reason="scam")
        saved = await storage.save_vacancies_returning([_make_vac()])
        await storage.enqueue_deliveries([(999, saved[0][0])])

        admin_user = SimpleNamespace(id=999, username="admin", full_name="Admin")
        cb = SimpleNamespace(
            from_user=admin_user,
            bot=SimpleNamespace(send_message=AsyncMock()),
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            answer=AsyncMock(),
        )

        # Toggle no_experience_only (starts True by default -> False -> True)
        await handle_vac_settings_callback(
            cb, VacSettingsCB(action="toggle_anti", value="no_experience_only")
        )
        uf = await storage.get_user_filter(999)
        assert uf.no_experience_only is False
        await handle_vac_settings_callback(
            cb, VacSettingsCB(action="toggle_anti", value="no_experience_only")
        )
        uf = await storage.get_user_filter(999)
        assert uf.no_experience_only is True

        # Open quality menu & set 65
        await handle_vac_settings_callback(cb, VacSettingsCB(action="menu", value="quality"))
        await handle_vac_settings_callback(cb, VacSettingsCB(action="set_quality", value="65"))
        uf = await storage.get_user_filter(999)
        assert uf.min_quality_score == 65

        # Non-admin cannot purge
        other_msg = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            answer=AsyncMock(),
        )
        await handle_vac_purge_old(other_msg)
        assert other_msg.answer.await_count == 0
        assert len(await storage.list_recent_vacancies(limit=10)) == 1

        # Admin purges vacancies only
        admin_msg = SimpleNamespace(from_user=admin_user, answer=AsyncMock())
        await handle_vac_purge_old(admin_msg)
        assert admin_msg.answer.await_count == 1
        assert await storage.list_recent_vacancies(limit=10) == []
        assert await storage.fetch_pending_deliveries() == []
        # Users, filters, blocklist preserved
        assert await storage.get_user(999) is not None
        assert (await storage.get_user_filter(999)).min_quality_score == 65
        assert len(await storage.list_blocklist_rules()) == 1

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)
