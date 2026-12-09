from __future__ import annotations

import asyncio

from src.ui_icons import ICONS, btn, ico
from src.vacancies.matcher import match_vacancies_fanout, match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy
from src.vacancies.quality import assess_vacancy_quality
from src.vacancies.storage import InMemoryVacancyStorage, VacUser, VacUserFilter


def _make_tg_vac(**overrides) -> NormalizedVacancy:
    defaults = dict(
        source="tg",
        external_id="noexperience/1001",
        content_hash="hash_tg_1001",
        title="Оператор чат-поддержки",
        employer_id=None,
        employer_name="@noexperience",
        salary_from=None,
        salary_to=None,
        currency="RUR",
        city_or_region="РФ / Удалённо",
        url="https://t.me/noexperience/1001",
        description_clean=(
            "Ищем специалиста в чат-поддержку для удаленной работы из дома. "
            "Задачи: отвечать клиентам в переписке в Telegram и CRM, помогать с заказами "
            "и передавать сложные тикеты инженерам. Стабильные выплаты два раза в месяц."
        ),
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
        has_calls=False,
        has_sales=False,
        is_courier_or_field=False,
        bait_score=0,
        bait_verdict="clean",
        experience_level="unknown",
        no_experience_ok=False,
        requires_portfolio=False,
        quality_score=50,
    )
    defaults.update(overrides)
    return NormalizedVacancy(**defaults)


def test_no_experience_only_allows_unknown_and_junior_blocks_middle_and_portfolio():
    user = VacUser(telegram_id=101, access_status="approved", is_active=True)
    uf = VacUserFilter(user_id=101, no_experience_only=True, strict_remote_only=True, min_quality_score=45)

    v_unknown = _make_tg_vac(experience_level="unknown", no_experience_ok=False, requires_portfolio=False, quality_score=50)
    v_junior = _make_tg_vac(experience_level="junior", no_experience_ok=False, requires_portfolio=False, quality_score=55)
    v_no_exp = _make_tg_vac(experience_level="no_exp", no_experience_ok=True, requires_portfolio=False, quality_score=60)
    v_middle = _make_tg_vac(experience_level="middle_plus", no_experience_ok=False, requires_portfolio=False, quality_score=80)
    v_portfolio = _make_tg_vac(experience_level="unknown", no_experience_ok=False, requires_portfolio=True, quality_score=75)
    v_no_exp_portfolio = _make_tg_vac(experience_level="no_exp", no_experience_ok=True, requires_portfolio=True, quality_score=85)

    assert match_vacancy_for_user(v_unknown, user, uf) is True
    assert match_vacancy_for_user(v_junior, user, uf) is True
    assert match_vacancy_for_user(v_no_exp, user, uf) is True
    assert match_vacancy_for_user(v_middle, user, uf) is False
    assert match_vacancy_for_user(v_portfolio, user, uf) is False
    assert match_vacancy_for_user(v_no_exp_portfolio, user, uf) is False


def test_tg_beginner_channel_unknown_becomes_no_exp_and_passes_quality_threshold():
    # Post from @noexperience without explicit "без опыта" and without explicit salary
    vac = _make_tg_vac(
        employer_name="@noexperience",
        external_id="noexperience/777",
        salary_from=None,
        salary_to=None,
    )
    qa = assess_vacancy_quality(vac)
    assert qa.experience_level == "no_exp"
    assert qa.no_experience_ok is True
    assert qa.requires_portfolio is False
    assert qa.quality_score >= 45
    assert "без опыта" in qa.quality_highlights

    # Post from @nanyatassistenta without explicit "без опыта"
    vac_assist = _make_tg_vac(
        employer_name="@nanyatassistenta",
        external_id="nanyatassistenta/888",
        title="Личный ассистент предпринимателя",
        categories=["assistant"],
        description_clean=(
            "Требуется удаленный ассистент для ведения календаря, таблиц и переписки с подрядчиками. "
            "Формат полностью дистанционный, понятные ежедневные задачи, все инструкции и регламенты есть."
        ),
    )
    qa_assist = assess_vacancy_quality(vac_assist)
    assert qa_assist.experience_level == "no_exp"
    assert qa_assist.no_experience_ok is True
    assert qa_assist.quality_score >= 45

    # If middle_plus markers exist even inside @noexperience, keep middle_plus
    vac_senior = _make_tg_vac(
        employer_name="@noexperience",
        title="Senior специалист поддержки",
        description_clean="Требуется коммерческий опыт от 3 лет в аналогичной должности, полностью удаленно.",
    )
    qa_senior = assess_vacancy_quality(vac_senior)
    assert qa_senior.experience_level == "middle_plus"
    assert qa_senior.no_experience_ok is False


def test_default_profile_fanout_enqueues_clean_tg_vacancy_without_salary():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        user = await storage.upsert_user(555, username="tester", access_status="approved")
        uf = await storage.ensure_default_filter(555)

        vac = _make_tg_vac()
        qa = assess_vacancy_quality(vac)
        vac.experience_level = qa.experience_level
        vac.no_experience_ok = qa.no_experience_ok
        vac.requires_portfolio = qa.requires_portfolio
        vac.quality_score = qa.quality_score
        vac.quality_highlights = qa.quality_highlights
        vac.summary_clean = qa.summary_clean

        saved = await storage.save_vacancies_returning([vac])
        pairs = match_vacancies_fanout(saved, [(user, uf)])
        assert len(pairs) == 1
        assert pairs[0][0] == 555

    asyncio.run(_run())


def test_ui_icons_forbids_desktop_colored_emoji_fallbacks():
    forbidden = {"↗", "⚙", "▶"}
    for key, (_emoji_id, fallback) in ICONS.items():
        for ch in forbidden:
            assert ch not in fallback, f"Forbidden fallback {ch!r} in ICONS[{key!r}]"

    assert ico("link", use_custom=False) == "→"
    assert ico("channel", use_custom=False) == "→"
    assert ico("settings", use_custom=False) == "◈"
    assert ico("play", use_custom=False) == "▷"
    assert btn("Откликнуться", icon_key="link", url="https://example.com", use_custom=False).text == "→ Откликнуться"
    assert btn("Настройки", icon_key="settings", callback_data="x", use_custom=False).text == "◈ Настройки"
    assert btn("Запустить", icon_key="play", callback_data="x", use_custom=False).text == "▷ Запустить"


def test_v26_default_quality_35_and_short_no_exp_tg_without_salary():
    uf = VacUserFilter(user_id=777)
    assert uf.min_quality_score == 35

    short_vac = _make_tg_vac(
        employer_name="@rabota_doma",
        external_id="rabota_doma/9001",
        title="Модератор чата без опыта",
        categories=["moderator"],
        salary_from=None,
        salary_to=None,
        description_clean=(
            "Ищем модератора в Telegram-чат, можно без опыта. Полностью удаленно, "
            "отвечать на вопросы участников и следить за порядком."
        ),
    )
    qa = assess_vacancy_quality(short_vac)
    assert qa.no_experience_ok is True
    assert qa.quality_score >= 35

    short_vac.experience_level = qa.experience_level
    short_vac.no_experience_ok = qa.no_experience_ok
    short_vac.requires_portfolio = qa.requires_portfolio
    short_vac.quality_score = qa.quality_score
    user = VacUser(telegram_id=777, access_status="approved", is_active=True)
    assert match_vacancy_for_user(short_vac, user, uf) is True
