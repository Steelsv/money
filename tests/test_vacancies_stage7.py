from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from src.vacancies.antifraud import (
    LLM_DAILY_QUOTA,
    analyze_vacancy_heuristics,
    evaluate_gray_zone_with_llm,
)
from src.vacancies.dispatcher import (
    VacCardCB,
    build_vacancy_dm_keyboard,
    build_vacancy_dm_text,
    can_mute_employer,
)
from src.vacancies.matcher import match_vacancy_for_user
from src.vacancies.models import (
    NormalizedVacancy,
    compute_vacancy_content_hash,
    extract_ru_salary_range,
)
from src.vacancies.quality import assess_vacancy_quality, build_clean_summary
from src.vacancies.router import (
    _build_categories_menu,
    _build_settings_main_keyboard,
    _format_approved_summary,
    handle_vac_card_callback,
)
from src.vacancies.storage import (
    InMemoryVacancyStorage,
    PostgresVacancyStorage,
    VacUser,
    VacUserFilter,
    set_vacancy_storage,
)
from src.vacancies import worker as vac_worker


def _make_sample_vacancy(**overrides) -> NormalizedVacancy:
    defaults = dict(
        source="hh",
        external_id="v1",
        content_hash="h1",
        title="Специалист чат-поддержки",
        employer_id="emp_1",
        employer_name="Acme Tech",
        salary_from=55_000,
        salary_to=70_000,
        currency="RUR",
        city_or_region="РФ / Удалённо",
        url="https://hh.ru/vacancy/123",
        description_clean=(
            "Удалённая работа в чате без звонков. Оплачиваемое обучение с нуля, "
            "официальное оформление по ТК РФ, график 5/2. Отвечать пользователям в тикетах."
        ),
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
        bait_verdict="clean",
        bait_score=0,
        no_experience_ok=True,
        requires_portfolio=False,
        experience_level="no_exp",
        quality_score=80,
        quality_highlights=["без опыта", "обучение с нуля", "без звонков"],
        summary_clean="Удалённая работа в чате без звонков. Оплачиваемое обучение с нуля.",
    )
    defaults.update(overrides)
    return NormalizedVacancy(**defaults)


def test_dm_card_compact_vs_expanded_and_keyboards():
    vac = _make_sample_vacancy()

    compact = build_vacancy_dm_text(vac, expanded=False)
    expanded = build_vacancy_dm_text(vac, expanded=True)

    assert "<b>Новая вакансия</b>" in compact
    assert "Специалист чат-поддержки" in compact
    assert "55 000–70 000 ₽" in compact
    assert "Топ-предложение (80/100)" in compact
    assert "<b>Описание</b>" not in compact

    assert "<b>Описание</b>" in expanded
    assert "<blockquote expandable>" in expanded
    assert "<b>Условия и проверка:</b>" in expanded
    assert "<blockquote>" in expanded
    assert "Направления: Чат-поддержка" in expanded
    assert "Отвечать пользователям в тикетах." in expanded

    kb_compact = build_vacancy_dm_keyboard(
        delivery_id=10,
        vacancy_id=42,
        url=vac.url,
        expanded=False,
        can_mute_employer=can_mute_employer(vac),
    )
    assert len(kb_compact.inline_keyboard) == 1
    assert [b.text for b in kb_compact.inline_keyboard[0]] == ["› Открыть вакансию"]
    assert kb_compact.inline_keyboard[0][0].icon_custom_emoji_id is None

    kb_expanded = build_vacancy_dm_keyboard(
        delivery_id=10,
        vacancy_id=42,
        url=vac.url,
        expanded=True,
        can_mute_employer=True,
    )
    assert len(kb_expanded.inline_keyboard) == 3
    assert [b.text for b in kb_expanded.inline_keyboard[0]] == ["→ Откликнуться"]
    assert [b.text for b in kb_expanded.inline_keyboard[1]] == ["‹ Свернуть", "⚑ Пожаловаться"]
    assert [b.text for b in kb_expanded.inline_keyboard[2]] == ["⊘ Скрыть компанию"]

    # @channel employer cannot be muted via company button
    tg_vac = _make_sample_vacancy(source="tg", employer_name="@remote_jobs")
    assert can_mute_employer(tg_vac) is False
    kb_no_mute = build_vacancy_dm_keyboard(
        delivery_id=10,
        vacancy_id=42,
        url=vac.url,
        expanded=True,
        can_mute_employer=can_mute_employer(tg_vac),
    )
    assert len(kb_no_mute.inline_keyboard) == 2
    assert [b.text for b in kb_no_mute.inline_keyboard[1]] == ["‹ Свернуть", "⚑ Пожаловаться"]


def test_vac_card_callbacks_expand_collapse_and_mute_emp():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        try:
            await storage.upsert_user(telegram_id=1001, username="tester", access_status="approved")
            await storage.ensure_default_filter(1001)
            vac = _make_sample_vacancy(employer_name="SpamCorp LLC")
            saved = await storage.save_vacancies_returning([vac])
            vac_id = saved[0][0]

            msg = SimpleNamespace(edit_text=AsyncMock())
            cb = SimpleNamespace(
                from_user=SimpleNamespace(id=1001),
                message=msg,
                answer=AsyncMock(),
            )

            # 1. expand
            await handle_vac_card_callback(
                cb, VacCardCB(action="expand", vacancy_id=vac_id, delivery_id=5)
            )
            msg.edit_text.assert_awaited_once()
            expanded_text = msg.edit_text.call_args.args[0]
            assert "<b>Описание</b>" in expanded_text
            assert "<blockquote expandable>" in expanded_text
            exp_kb = msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
            assert exp_kb[0][0].text == "→ Откликнуться"
            assert exp_kb[1][0].text == "‹ Свернуть"

            # 2. collapse
            msg.edit_text.reset_mock()
            await handle_vac_card_callback(
                cb, VacCardCB(action="collapse", vacancy_id=vac_id, delivery_id=5)
            )
            msg.edit_text.assert_awaited_once()
            compact_text = msg.edit_text.call_args.args[0]
            assert "<b>Описание</b>" not in compact_text
            assert "<b>Новая вакансия</b>" in compact_text
            assert msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "› Открыть вакансию"

            # 3. mute_emp
            cb.answer.reset_mock()
            await handle_vac_card_callback(
                cb, VacCardCB(action="mute_emp", vacancy_id=vac_id, delivery_id=5)
            )
            uf = await storage.get_user_filter(1001)
            assert uf is not None
            assert "spamcorp llc" in uf.exclude_keywords
            cb.answer.assert_awaited_once_with(
                "Вакансии от этой компании больше не придут", show_alert=False
            )

            # 4. missing vacancy
            cb.answer.reset_mock()
            await handle_vac_card_callback(
                cb, VacCardCB(action="expand", vacancy_id=999999, delivery_id=5)
            )
            cb.answer.assert_awaited_once_with("Вакансия устарела", show_alert=True)
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


def test_call_center_and_warm_calls_detected_and_filtered():
    vac = NormalizedVacancy(
        source="hh",
        external_id="cc1",
        content_hash="cc_hash",
        title="Оператор контактного центра (исходящие, тёплые звонки)",
        employer_name="CallCo",
        description_clean="Работа из дома, обработка заявок в контактном центре, тёплые звонки клиентам.",
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
    )
    analysis = analyze_vacancy_heuristics(vac)
    assert analysis.has_calls is True

    vac.has_calls = analysis.has_calls
    vac.bait_verdict = "clean"

    user = VacUser(telegram_id=1, access_status="approved", is_active=True)
    uf_no_calls = VacUserFilter(
        user_id=1,
        no_calls=True,
        no_sales=False,
        no_experience_only=False,
        min_quality_score=0,
    )
    uf_allow_calls = VacUserFilter(
        user_id=1,
        no_calls=False,
        no_sales=False,
        no_experience_only=False,
        min_quality_score=0,
    )

    assert match_vacancy_for_user(vac, user, uf_no_calls) is False
    assert match_vacancy_for_user(vac, user, uf_allow_calls) is True


def test_batch_dedup_by_content_hash_in_ingest_cycle(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        await storage.upsert_user(telegram_id=77, username="u77", access_status="approved")
        await storage.update_user_filter(77, no_calls=True, no_sales=True, strict_remote_only=True)

        shared_hash = compute_vacancy_content_hash(
            "TechCo",
            "Специалист чат-поддержки",
            "Работа в чате без звонков и продаж, обучение с нуля, график 5/2.",
        )
        dup1 = NormalizedVacancy(
            source="habr",
            external_id="habr_101",
            content_hash=shared_hash,
            title="Специалист чат-поддержки",
            employer_name="TechCo",
            salary_from=55_000,
            salary_to=65_000,
            currency="RUR",
            url="https://career.habr.com/vacancies/101",
            description_clean="Работа в чате без звонков и продаж, обучение с нуля, график 5/2.",
            work_format_ids=["REMOTE"],
            categories=["support_chat"],
        )
        dup2 = NormalizedVacancy(
            source="habr",
            external_id="habr_102",
            content_hash=shared_hash,
            title="Специалист чат-поддержки",
            employer_name="TechCo",
            salary_from=55_000,
            salary_to=65_000,
            currency="RUR",
            url="https://career.habr.com/vacancies/102",
            description_clean="Работа в чате без звонков и продаж, обучение с нуля, график 5/2.",
            work_format_ids=["REMOTE"],
            categories=["support_chat"],
        )

        async def _fake_habr(*args, **kwargs):
            return [dup1, dup2]

        async def _fake_tg(*args, **kwargs):
            return []

        monkeypatch.setattr(vac_worker, "fetch_habr_remote_vacancies", _fake_habr)
        monkeypatch.setattr(vac_worker, "fetch_tg_job_channels", _fake_tg)
        monkeypatch.setattr(vac_worker, "fetch_kadrof_remote_vacancies", _fake_tg)
        monkeypatch.setattr(vac_worker, "fetch_budu_remote_vacancies", _fake_tg)

        res = await vac_worker.run_vacancy_ingest_cycle(
            storage=storage,
            hh_access_token="",
            tg_channels=(),
        )
        assert res["saved_new"] == 1
        assert res["enqueued"] == 1
        pending = await storage.fetch_pending_deliveries(limit=10)
        assert len(pending) == 1

    asyncio.run(_run())


def test_usd_eur_salary_extraction_matching_and_dm_formatting():
    assert extract_ru_salary_range("Growth Manager (от 4 500 до 6 000 $)") == (4500, 6000, "USD")
    assert extract_ru_salary_range("Senior QA 4500-6000$") == (4500, 6000, "USD")
    assert extract_ru_salary_range("Product Designer 4 500$ - 6 000$") == (4500, 6000, "USD")
    assert extract_ru_salary_range("Backend Dev от 3000 USD") == (3000, None, "USD")
    assert extract_ru_salary_range("Data Analyst до 5 000 €") == (None, 5000, "EUR")
    assert extract_ru_salary_range("DevOps 4000 EUR") == (4000, 4000, "EUR")

    vac_usd = _make_sample_vacancy(salary_from=4500, salary_to=6000, currency="USD")
    dm_usd = build_vacancy_dm_text(vac_usd, expanded=False)
    assert "4 500–6 000 $" in dm_usd

    vac_eur = _make_sample_vacancy(salary_from=None, salary_to=5000, currency="EUR")
    dm_eur = build_vacancy_dm_text(vac_eur, expanded=False)
    assert "до 5 000 €" in dm_eur

    # Matcher converts USD*90 / EUR*98 against min_salary_rub
    user = VacUser(telegram_id=1, access_status="approved", is_active=True)
    uf_high = VacUserFilter(user_id=1, min_salary_rub=150_000, include_no_salary=False)
    assert match_vacancy_for_user(vac_usd, user, uf_high) is True
    assert match_vacancy_for_user(vac_eur, user, uf_high) is True

    vac_small_usd = _make_sample_vacancy(salary_from=500, salary_to=800, currency="USD")
    assert match_vacancy_for_user(vac_small_usd, user, uf_high) is False


def test_clean_summary_strips_habr_city_and_empty_skills():
    raw = (
        "Новосибирск (Россия). Полный рабочий день. Можно удалённо. "
        "Ищем тестировщика для проверки веб-приложений и мобильных клиентов. "
        "Требуемые навыки: , ."
    )
    cleaned = build_clean_summary("QA Engineer", raw, "HabrCo")
    assert "Новосибирск (Россия)" not in cleaned
    assert "Требуемые навыки" not in cleaned
    assert "Ищем тестировщика" in cleaned


def test_inmemory_fl_seen_hashes_persistence_and_trim():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()

        assert await storage.load_fl_seen_hashes() == set()

        await storage.save_fl_seen_hashes({"h1", "h2", "h3"}, max_keep=5)
        loaded = await storage.load_fl_seen_hashes(limit=10)
        assert loaded == {"h1", "h2", "h3"}

        # Trim to max_keep=2
        await storage.save_fl_seen_hashes({"h4", "h5"}, max_keep=2)
        trimmed = await storage.load_fl_seen_hashes(limit=10)
        assert len(trimmed) == 2

    asyncio.run(_run())


def test_storage_work_format_ids_and_list_recent_external_ids():
    # Verify PostgresVacancyStorage._row_to_vacancy restores work_format_ids
    fake_row = {
        "source": "habr",
        "external_id": "habr_101",
        "content_hash": "ch_101",
        "title": "Python Junior",
        "employer_id": "e1",
        "employer_name": "Acme",
        "salary_from": 80_000,
        "salary_to": 100_000,
        "currency": "RUR",
        "city_or_region": "Москва",
        "url": "https://career.habr.com/vacancies/101",
        "description_clean": "Удалённая работа.",
        "categories": ["it"],
        "work_format_ids": ["REMOTE"],
        "published_at": datetime.now(timezone.utc),
        "has_calls": False,
        "has_sales": False,
        "is_courier_or_field": False,
        "bait_score": 0,
        "bait_verdict": "clean",
        "bait_reasons": "[]",
        "llm_checked": False,
        "experience_level": "junior",
        "no_experience_ok": False,
        "requires_portfolio": False,
        "quality_score": 60,
        "quality_highlights": "[]",
        "summary_clean": "",
    }
    restored = PostgresVacancyStorage._row_to_vacancy(fake_row)
    assert restored.work_format_ids == ["REMOTE"]

    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        v1 = _make_sample_vacancy(source="habr", external_id="h1", content_hash="c1", work_format_ids=["REMOTE"])
        v2 = _make_sample_vacancy(source="habr", external_id="h2", content_hash="c2", work_format_ids=["HYBRID"])
        v3 = _make_sample_vacancy(source="tg", external_id="t1", content_hash="c3", work_format_ids=["REMOTE"])
        await storage.save_vacancies_returning([v1, v2, v3])

        # Tie-breaker id DESC: h2 must come before h1 when saved in same timestamp
        recent_habr = await storage.list_recent_vacancies(limit=10, source="habr")
        assert [v.external_id for v in recent_habr] == ["h2", "h1"]
        assert recent_habr[0].work_format_ids == ["HYBRID"]
        assert recent_habr[1].work_format_ids == ["REMOTE"]

        habr_ids = await storage.list_recent_external_ids("habr", limit=1)
        assert habr_ids == {"h2"}
        all_habr_ids = await storage.list_recent_external_ids("habr", limit=10)
        assert all_habr_ids == {"h1", "h2"}
        tg_ids = await storage.list_recent_external_ids("tg", limit=10)
        assert tg_ids == {"t1"}

    asyncio.run(_run())


def test_llm_daily_quota_not_consumed_on_http_error_and_consumed_on_200():
    LLM_DAILY_QUOTA.reset()
    vac = _make_sample_vacancy()
    seen_payloads = []

    def _handler_500(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(request.read())
        return httpx.Response(500, json={"error": "server error"})

    def _handler_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    def _handler_200(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"is_bait_and_switch": false, "is_real_remote": true, "short_reason": "ok"}'
                        },
                    }
                ]
            },
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_500)) as c500:
            res500 = await evaluate_gray_zone_with_llm(vac, c500, "k", "https://api.test/v1", "m")
            assert res500 is None
            assert LLM_DAILY_QUOTA.current_count() == 0

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_429)) as c429:
            res429 = await evaluate_gray_zone_with_llm(vac, c429, "k", "https://api.test/v1", "m")
            assert res429 is None
            assert LLM_DAILY_QUOTA.current_count() == 0

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_200)) as c200:
            res200 = await evaluate_gray_zone_with_llm(vac, c200, "k", "https://api.test/v1", "m")
            assert res200 is not None
            assert res200["is_real_remote"] is True
            assert LLM_DAILY_QUOTA.current_count() == 1

    try:
        asyncio.run(_run())
        assert b'"max_tokens":1200' in seen_payloads[0].replace(b" ", b"")
    finally:
        LLM_DAILY_QUOTA.reset()


def test_no_experience_only_allows_junior_without_portfolio_and_blocks_middle_plus():
    user = VacUser(telegram_id=1, access_status="approved", is_active=True)
    uf = VacUserFilter(user_id=1, no_experience_only=True, strict_remote_only=True)

    v_junior = _make_sample_vacancy(
        experience_level="junior",
        no_experience_ok=False,
        requires_portfolio=False,
    )
    v_junior_port = _make_sample_vacancy(
        experience_level="junior",
        no_experience_ok=False,
        requires_portfolio=True,
    )
    v_middle = _make_sample_vacancy(
        experience_level="middle_plus",
        no_experience_ok=False,
        requires_portfolio=False,
    )
    v_unknown = _make_sample_vacancy(
        experience_level="unknown",
        no_experience_ok=False,
        requires_portfolio=False,
    )

    assert match_vacancy_for_user(v_junior, user, uf) is True
    assert match_vacancy_for_user(v_junior_port, user, uf) is False
    assert match_vacancy_for_user(v_middle, user, uf) is False
    assert match_vacancy_for_user(v_unknown, user, uf) is True


def test_quality_score_applies_usd_eur_salary_bonus():
    v_no_sal = _make_sample_vacancy(
        salary_from=None,
        salary_to=None,
        currency="USD",
        description_clean="Удалённая работа в чате без звонков. Оформление по ТК РФ, понятный график 5/2.",
    )
    v_usd = _make_sample_vacancy(
        salary_from=1000,
        salary_to=1500,
        currency="USD",
        description_clean="Удалённая работа в чате без звонков. Оформление по ТК РФ, понятный график 5/2.",
    )
    q_no_sal = assess_vacancy_quality(v_no_sal)
    q_usd = assess_vacancy_quality(v_usd)
    assert q_usd.quality_score >= q_no_sal.quality_score + 20


def test_jobs_grid_menus_and_blockquote_summary():
    user = VacUser(telegram_id=1, access_status="approved", is_active=True)
    uf = VacUserFilter(user_id=1, categories=["it", "support_chat"])

    summary = _format_approved_summary(user, uf)
    assert "<blockquote>" in summary
    assert "</blockquote>" in summary

    kb = _build_settings_main_keyboard(user)
    assert len(kb.inline_keyboard) == 8
    assert [len(row) for row in kb.inline_keyboard] == [2, 2, 2, 1, 1, 1, 1, 1]
    assert kb.inline_keyboard[3][0].text == "⌕ Свежие подходящие"
    assert kb.inline_keyboard[4][0].text == "⏸ Пауза рассылки"
    assert kb.inline_keyboard[5][0].text == "◆ Дайджест (18:00 МСК): Вкл"
    assert kb.inline_keyboard[6][0].text == "★ Подписка / Тариф"
    assert kb.inline_keyboard[7][0].text == "↻ Сбросить к дефолту"

    _, cats_kb = _build_categories_menu(uf)
    assert all(len(row) <= 2 for row in cats_kb.inline_keyboard[:-1])
    assert [b.text for b in cats_kb.inline_keyboard[-1]] == ["‹ Главное меню"]
