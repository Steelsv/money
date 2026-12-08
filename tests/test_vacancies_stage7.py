from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.vacancies.antifraud import analyze_vacancy_heuristics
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
from src.vacancies.quality import build_clean_summary
from src.vacancies.router import handle_vac_card_callback
from src.vacancies.storage import (
    InMemoryVacancyStorage,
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

    assert "<blockquote>" in compact
    assert "Специалист чат-поддержки" in compact
    assert "55 000–70 000 ₽" in compact
    assert "📋 Описание и условия:" not in compact

    assert "📋 Описание и условия:" in expanded
    assert "🛡 Проверка фильтров:" in expanded
    assert expanded.count("<blockquote>") == 2
    assert "Направления: Чат-поддержка" in expanded
    assert "Отвечать пользователям в тикетах." in expanded

    kb_compact = build_vacancy_dm_keyboard(
        delivery_id=10,
        vacancy_id=42,
        url=vac.url,
        expanded=False,
        can_mute_employer=can_mute_employer(vac),
    )
    row1_texts = [b.text for b in kb_compact.inline_keyboard[0]]
    row2_texts = [b.text for b in kb_compact.inline_keyboard[1]]
    assert row1_texts == ["📖 Подробнее", "🔗 Откликнуться"]
    assert row2_texts == ["🚩 Развод / Звонки", "🔕 Скрыть компанию"]

    kb_expanded = build_vacancy_dm_keyboard(
        delivery_id=10,
        vacancy_id=42,
        url=vac.url,
        expanded=True,
        can_mute_employer=True,
    )
    assert kb_expanded.inline_keyboard[0][0].text == "◀️ Свернуть"

    # @channel employer cannot be muted via company button
    tg_vac = _make_sample_vacancy(source="tg", employer_name="@remote_jobs")
    assert can_mute_employer(tg_vac) is False
    kb_no_mute = build_vacancy_dm_keyboard(
        delivery_id=10,
        vacancy_id=42,
        url=vac.url,
        expanded=False,
        can_mute_employer=can_mute_employer(tg_vac),
    )
    assert [b.text for b in kb_no_mute.inline_keyboard[1]] == ["🚩 Развод / Звонки"]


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
            assert "📋 Описание и условия:" in expanded_text
            assert msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "◀️ Свернуть"

            # 2. collapse
            msg.edit_text.reset_mock()
            await handle_vac_card_callback(
                cb, VacCardCB(action="collapse", vacancy_id=vac_id, delivery_id=5)
            )
            msg.edit_text.assert_awaited_once()
            compact_text = msg.edit_text.call_args.args[0]
            assert "📋 Описание и условия:" not in compact_text
            assert msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "📖 Подробнее"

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
    uf_no_calls = VacUserFilter(user_id=1, no_calls=True, no_sales=False)
    uf_allow_calls = VacUserFilter(user_id=1, no_calls=False, no_sales=False)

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
