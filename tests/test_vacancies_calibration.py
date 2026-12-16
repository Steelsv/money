from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx

from src.vacancies.antifraud import analyze_vacancy_heuristics
from src.vacancies.dispatcher import build_vacancy_dm_text
from src.vacancies.matcher import match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy, detect_vacancy_categories
from src.vacancies.sources.habr_career import fetch_habr_remote_vacancies
from src.vacancies.sources.tg_jobs import (
    _extract_tg_title,
    _is_editorial_or_digest,
    _is_resume_post,
    fetch_tg_job_channels,
)
from src.vacancies.storage import VacUser, VacUserFilter


def _make_user() -> VacUser:
    return VacUser(telegram_id=101, access_status="approved", is_active=True)


def _make_tg_html(posts: list[tuple[str, str, str]]) -> str:
    blocks = []
    for data_post, dt_iso, text_html in posts:
        blocks.append(
            f"""
            <div class="tgme_widget_message" data-post="{data_post}">
              <div class="tgme_widget_message_text">{text_html}</div>
              <a class="tgme_widget_message_date" href="https://t.me/{data_post}">
                <time datetime="{dt_iso}"></time>
              </a>
            </div>
            """
        )
    return "<html><body>" + "\n".join(blocks) + "</body></html>"


def test_call_center_operator_detected_and_filtered():
    vac = NormalizedVacancy(
        source="hh",
        external_id="cal-1",
        content_hash="h1",
        title="Оператор call-центра",
        description_clean="Работа из дома по графику 2/2, видео-аудиосвязь с клиентами.",
        work_format_ids=["REMOTE"],
        categories=["other"],
    )
    res = analyze_vacancy_heuristics(vac)
    assert res.has_calls is True
    vac.bait_verdict = res.bait_verdict
    vac.has_calls = res.has_calls
    vac.has_sales = res.has_sales
    vac.is_courier_or_field = res.is_courier_or_field

    user = _make_user()
    f_no_calls = VacUserFilter(user_id=101, no_calls=True, no_sales=False, strict_remote_only=True)
    assert match_vacancy_for_user(vac, user, f_no_calls) is False


def test_real_estate_sales_field_and_salary_bait_rejected():
    vac = NormalizedVacancy(
        source="hh",
        external_id="cal-2",
        content_hash="h2",
        title="Менеджер по продажам новостроек",
        description_clean=(
            "От 900 000 ₽ • Без опыта. Работа с выездами на показы и сделки. "
            "Высокий % от продаж, отдел продаж обучает с нуля."
        ),
        salary_from=900_000,
        currency="RUR",
        work_format_ids=["REMOTE"],
    )
    res = analyze_vacancy_heuristics(vac)
    assert res.bait_verdict == "rejected"
    assert res.is_courier_or_field is True
    assert res.has_sales is True
    assert "salary_anomaly_bait" in res.bait_reasons


def test_honest_course_sales_clean_but_filtered_by_no_sales():
    vac = NormalizedVacancy(
        source="hh",
        external_id="cal-3",
        content_hash="h3",
        title="Менеджер по продажам курсов",
        description_clean=(
            "Удалённая работа в онлайн-школе: обрабатывать входящие заявки, "
            "выявлять потребности клиентов и проводить презентацию продукта. "
            "Оклад + % от продаж."
        ),
        salary_from=70_000,
        salary_to=120_000,
        currency="RUR",
        work_format_ids=["REMOTE"],
        categories=["sales"],
    )
    res = analyze_vacancy_heuristics(vac)
    assert res.bait_verdict == "clean"
    assert res.has_sales is True

    vac.bait_verdict = res.bait_verdict
    vac.has_sales = res.has_sales
    vac.has_calls = res.has_calls
    vac.is_courier_or_field = res.is_courier_or_field

    user = _make_user()
    f_no_sales = VacUserFilter(
        user_id=101,
        categories=[],
        no_calls=False,
        no_sales=True,
        strict_remote_only=True,
        no_experience_only=False,
        min_quality_score=0,
    )
    f_allow_sales = VacUserFilter(
        user_id=101,
        categories=[],
        no_calls=False,
        no_sales=False,
        strict_remote_only=True,
        no_experience_only=False,
        min_quality_score=0,
    )
    assert match_vacancy_for_user(vac, user, f_no_sales) is False
    assert match_vacancy_for_user(vac, user, f_allow_sales) is True


def test_avito_scam_bait_rejected():
    vac = NormalizedVacancy(
        source="tg",
        external_id="cal-4",
        content_hash="h4",
        title="Подработка онлайн",
        description_clean=(
            "Проснулся. Зашел на Авито. На карте +14.000 рублей. "
            "Нужен помощник по размещению объявлений на Авито по готовым шаблонам."
        ),
        work_format_ids=["REMOTE"],
    )
    res = analyze_vacancy_heuristics(vac)
    assert res.bait_verdict == "rejected"
    assert res.bait_score >= 75


def test_sdek_crm_marketer_not_false_positive_courier():
    title = "CRM-маркетолог"
    desc = (
        "Компания СДЕК занимается доставкой посылок по всей стране и миру. "
        "Ищем CRM-маркетолога в команду e-commerce и интернет-рекламы. "
        "Полностью удалённый формат работы, оклад 130 000 ₽."
    )
    cats = detect_vacancy_categories(title, desc)
    assert "design_marketing" in cats

    vac = NormalizedVacancy(
        source="hh",
        external_id="cal-5",
        content_hash="h5",
        title=title,
        employer_name="СДЕК",
        description_clean=desc,
        salary_from=130_000,
        currency="RUR",
        work_format_ids=["REMOTE"],
        categories=cats,
    )
    res = analyze_vacancy_heuristics(vac)
    assert res.bait_verdict == "clean"
    assert res.is_courier_or_field is False


def test_tg_braille_whitespace_and_hashtags_title_extraction():
    raw = (
        "\u2800\n"
        "❗️❗️❗️❗️\n"
        "#ищу #ассистент\n"
        "Ассистент руководителя в онлайн-проект\n"
        "Удалённая работа, график 5/2, зарплата от 55 000 ₽."
    )
    title = _extract_tg_title(raw)
    assert title.startswith("Ассистент руководителя")


def test_tg_filters_resume_digest_editorial_and_offline_remote_flag():
    now_iso = datetime.now(timezone.utc).isoformat()
    resume_text = (
        "👤 Алёна Мошкова, 32 года<br>"
        "📌 О себе: опытный проджект-менеджер, ищу работу в стабильной команде "
        "на удалённый формат, готова приступить с понедельника. #резюме #ищуработу"
    )
    digest_text = (
        "Вакансии в маркетинге за неделю:<br>"
        "1. Таргетолог — Зарплата: 90 000 ₽, подробнее в канале.<br>"
        "2. SMM-менеджер — Зарплата: 70 000 ₽, подробнее по ссылке.<br>"
        "3. Копирайтер — Зарплата: 60 000 ₽, подробнее тут."
    )
    editorial_text = (
        "В Новом году точно сменю работу!<br>"
        "Откликаюсь на вакансии, а на собеседования не зовут — "
        "разбираем пять главных ошибок в сопроводительном письме и портфолио."
    )
    offline_text = (
        "Социальный помощник / Правительство Москвы<br>"
        "Требуется специалист в центр социального обслуживания. "
        "Обязанности: помощь жителям района, оформление документов. "
        "График 5/2, зарплата от 75 000 ₽."
    )
    remote_text = (
        "\u2800<br>"
        "#ищу<br>"
        "Ассистент руководителя в EdTech<br>"
        "Обязанности: ведение календаря и таблиц. "
        "Полностью удаленно, график 5/2, оплата от 60 000 ₽."
    )

    assert _is_resume_post(resume_text.replace("<br>", "\n")) is True
    assert _is_editorial_or_digest(digest_text.replace("<br>", "\n")) is True
    assert _is_editorial_or_digest(editorial_text.replace("<br>", "\n")) is True

    html_page = _make_tg_html(
        [
            ("jobs_ch/1", now_iso, resume_text),
            ("jobs_ch/2", now_iso, digest_text),
            ("jobs_ch/3", now_iso, editorial_text),
            ("jobs_ch/4", now_iso, offline_text),
            ("jobs_ch/5", now_iso, remote_text),
        ]
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_page)

    async def _run():
        transport = httpx.MockTransport(_handler)
        stats: dict = {}
        async with httpx.AsyncClient(transport=transport) as client:
            return (
                await fetch_tg_job_channels(client, ["jobs_ch"], stats_out=stats),
                stats,
            )

    vacancies, stats = asyncio.run(_run())
    assert stats["skipped_resume"] == 1
    assert stats["skipped_editorial"] == 2
    assert len(vacancies) == 2

    by_id = {v.external_id: v for v in vacancies}

    offline_vac = by_id["jobs_ch/4"]
    assert offline_vac.work_format_ids == ["UNKNOWN"]
    assert offline_vac.city_or_region == "Не уточнено"
    offline_vac.bait_verdict = "clean"
    user = _make_user()
    f_strict = VacUserFilter(user_id=101, strict_remote_only=True, no_calls=False, no_sales=False)
    assert match_vacancy_for_user(offline_vac, user, f_strict) is False

    remote_vac = by_id["jobs_ch/5"]
    assert remote_vac.title.startswith("Ассистент руководителя")
    assert remote_vac.work_format_ids == ["REMOTE"]
    assert remote_vac.city_or_region == "РФ / Удалённо"


def test_categories_lawyer_not_support_chat_and_dwh_is_it():
    lawyer_cats = detect_vacancy_categories(
        "Юрист",
        "Фоксфорд. Правовое сопровождение договоров, клиентский сервис и взаимодействие с командой.",
    )
    assert "support_chat" not in lawyer_cats

    dwh_cats = detect_vacancy_categories(
        "DWH Analyst",
        "Построение витрин данных и аналитических отчётов.",
    )
    assert "it" in dwh_cats


def test_habr_title_cleaned_and_dm_badge_honest():
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Habr Career</title>
        <item>
          <title>Требуется «QA Automation » (Москва)</title>
          <link>https://career.habr.com/vacancies/1000999</link>
          <description>Автоматизация тестирования backend-сервисов на Python. Удалённая работа.</description>
          <pubDate>Tue, 08 Dec 2026 10:00:00 +0000</pubDate>
        </item>
      </channel>
    </rss>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss_xml)

    async def _run():
        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_habr_remote_vacancies(client, limit=10)

    items = asyncio.run(_run())
    assert len(items) == 1
    vac = items[0]
    vac.bait_verdict = "clean"
    assert vac.title == "QA Automation (Москва)"
    assert "it" in vac.categories

    # No explicit "без звонков" in description -> neutral clean filter summary in expanded card
    dm_neutral = build_vacancy_dm_text(vac, expanded=True)
    assert "без звонков" not in dm_neutral
    assert "чисто (риск 0/100)" in dm_neutral

    # Explicit "без звонков" -> confirmed in expanded card
    vac.description_clean = "Только переписка в чате, без звонков и продаж."
    dm_confirmed = build_vacancy_dm_text(vac, expanded=True)
    assert "чисто (риск 0/100) · без звонков" in dm_confirmed

    # has_calls=True -> calls warning in expanded card
    vac.has_calls = True
    dm_calls = build_vacancy_dm_text(vac, expanded=True)
    assert "чисто (риск 0/100) · возможны звонки" in dm_calls


def test_support_chat_new_triggers():
    titles = [
        "Специалист службы поддержки (удалённо)",
        "Поддержка пользователей в онлайн-сервисе",
        "Поддержка клиентов онлайн",
        "Консультант в чат интернет-магазина",
        "Менеджер чата (без звонков)",
        "Чат-поддержка клиентов",
    ]
    for title in titles:
        cats = detect_vacancy_categories(title, "Удалённая работа, ответы в текстовом чате.")
        assert "support_chat" in cats, f"Expected support_chat for: {title}, got {cats}"


def test_voice_antifraud_patterns_and_negations():
    from src.vacancies.antifraud import analyze_vacancy_heuristics
    from src.vacancies.models import NormalizedVacancy, compute_vacancy_content_hash

    def _make_vac(title: str, desc: str) -> NormalizedVacancy:
        return NormalizedVacancy(
            source="habr",
            external_id="test_1",
            content_hash=compute_vacancy_content_hash("Acme", title, desc),
            title=title,
            employer_name="Acme",
            salary_from=50000,
            salary_to=70000,
            currency="RUR",
            city_or_region="РФ",
            url="https://example.com/1",
            description_clean=desc,
            categories=["support_chat"],
            work_format_ids=["REMOTE"],
        )

    # 1. Hidden voice/calls -> has_calls=True
    v_confirm = _make_vac(
        "Оператор чата",
        "Работа удалённо: обработка и подтверждение заявок, тёплая база, IP-телефония.",
    )
    a_confirm = analyze_vacancy_heuristics(v_confirm)
    assert a_confirm.has_calls is True

    v_headset = _make_vac(
        "Специалист поддержки",
        "Для работы потребуется стабильный интернет, гарнитура и микрофон, входящая линия.",
    )
    a_headset = analyze_vacancy_heuristics(v_headset)
    assert a_headset.has_calls is True

    # 2. High-risk disguised niche (БФЛ / банкротство физлиц) without "только чат" -> suspect
    v_bfl = _make_vac(
        "Менеджер без продаж",
        "Работа с клиентами по направлению банкротство физических лиц и списание долгов.",
    )
    a_bfl = analyze_vacancy_heuristics(v_bfl)
    assert a_bfl.bait_verdict in ("suspect", "rejected")
    assert "high_risk_disguised_sales_niche" in a_bfl.bait_reasons

    # 3. Explicit negation -> clean, has_calls=False
    v_chat = _make_vac(
        "Оператор чата",
        "Только чат, без звонков и обзвона клиентов, без продаж, сменный график.",
    )
    a_chat = analyze_vacancy_heuristics(v_chat)
    assert a_chat.has_calls is False
    assert a_chat.bait_verdict == "clean"


def test_content_hash_geo_vs_semantic_parens():
    from src.vacancies.models import compute_vacancy_content_hash

    desc = "Консультирование клиентов в текстовом чате, удалённо."
    h_msk = compute_vacancy_content_hash("Acme", "Оператор чата (Москва)", desc)
    h_spb = compute_vacancy_content_hash("Acme", "Оператор чата (Санкт-Петербург)", desc)
    assert h_msk == h_spb

    h_night = compute_vacancy_content_hash("Acme", "Оператор чата (ночная смена)", desc)
    h_day = compute_vacancy_content_hash("Acme", "Оператор чата (дневная смена)", desc)
    assert h_night != h_day

    h_lang = compute_vacancy_content_hash("Acme", "Оператор чата (английский язык)", desc)
    assert h_lang != h_msk


def test_llm_gate_skips_non_target_categories():
    import asyncio
    import json
    import httpx
    from src.vacancies.antifraud import LLM_DAILY_QUOTA, evaluate_vacancy_antifraud
    from src.vacancies.models import NormalizedVacancy

    LLM_DAILY_QUOTA.reset()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        payload = {
            "is_real_remote": True,
            "requires_voice_calls": False,
            "requires_sales": False,
            "is_courier_or_field": False,
            "is_bait_and_switch": False,
            "short_reason": "ok",
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(payload)}}]},
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # 1. Suspect vacancy outside target categories (categories=[]) -> NO LLM call
            v_empty_cat = NormalizedVacancy(
                source="habr",
                external_id="non_target_1",
                content_hash="h_non_target_1",
                title="Менеджер без продаж",
                description_clean="Работа по направлению банкротство физических лиц и списание долгов.",
                categories=[],
            )
            r1 = await evaluate_vacancy_antifraud(
                v_empty_cat,
                client=client,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="m",
                use_llm=True,
                max_llm_calls_per_day=50,
            )
            assert r1.bait_verdict == "suspect"
            assert r1.llm_checked is False

            # 2. High-quality IT vacancy (categories=["it"]) -> NO LLM call
            v_it = NormalizedVacancy(
                source="habr",
                external_id="non_target_2",
                content_hash="h_non_target_2",
                title="Python разработчик",
                employer_name="TechCo",
                salary_from=120000,
                salary_to=180000,
                currency="RUR",
                description_clean="Удалённо, без опыта в коммерческой разработке, гибкий график, оформление по ТК РФ.",
                categories=["it"],
            )
            r2 = await evaluate_vacancy_antifraud(
                v_it,
                client=client,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="m",
                use_llm=True,
                max_llm_calls_per_day=50,
            )
            assert v_it.quality_score >= 45
            assert r2.llm_checked is False

            # 3. Target category (support_chat) + suspect (BFL without calls/sales) -> LLM IS called
            v_target = NormalizedVacancy(
                source="tg",
                external_id="target_1",
                content_hash="h_target_1",
                title="Оператор чата поддержки",
                description_clean="Работа с входящими обращениями по банкротству физлиц (БФЛ) в CRM.",
                categories=["support_chat"],
            )
            r3 = await evaluate_vacancy_antifraud(
                v_target,
                client=client,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="m",
                use_llm=True,
                max_llm_calls_per_day=50,
            )
            assert r3.llm_checked is True

    asyncio.run(_run())
    assert len(calls) == 1
    LLM_DAILY_QUOTA.reset()


def test_llm_gate_skips_has_calls_and_has_sales():
    """Vacancies already flagged with has_calls or has_sales must NOT call Groq even in target categories."""
    from src.vacancies.antifraud import LLM_DAILY_QUOTA, evaluate_vacancy_antifraud

    LLM_DAILY_QUOTA.reset()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            v_calls = NormalizedVacancy(
                source="tg",
                external_id="calls_1",
                content_hash="h_calls_1",
                title="Оператор чата поддержки",
                salary_from=55000,
                salary_to=70000,
                currency="RUR",
                description_clean="Удалённо, без опыта, обучение. Работа на входящей линии и подтверждение заявок по IP-телефонии.",
                categories=["support_chat"],
            )
            r_calls = await evaluate_vacancy_antifraud(
                v_calls,
                client=client,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="openai/gpt-oss-120b",
                use_llm=True,
                max_llm_calls_per_day=50,
            )
            assert r_calls.has_calls is True
            assert r_calls.llm_checked is False

            v_sales = NormalizedVacancy(
                source="tg",
                external_id="sales_1",
                content_hash="h_sales_1",
                title="Оператор чата поддержки",
                salary_from=55000,
                salary_to=70000,
                currency="RUR",
                description_clean="Удалённо, без опыта, обучение. Консультирование и допродажи услуг клиентам в чате.",
                categories=["support_chat"],
            )
            r_sales = await evaluate_vacancy_antifraud(
                v_sales,
                client=client,
                llm_api_key="k",
                llm_base_url="https://api.test/v1",
                llm_model="openai/gpt-oss-120b",
                use_llm=True,
                max_llm_calls_per_day=50,
            )
            assert r_sales.has_sales is True
            assert r_sales.llm_checked is False

    asyncio.run(_run())
    assert len(calls) == 0
    LLM_DAILY_QUOTA.reset()
