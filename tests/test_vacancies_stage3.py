import asyncio
import json
from types import SimpleNamespace

import httpx

from src.config import settings
from src.vacancies.antifraud import (
    analyze_vacancy_heuristics,
    evaluate_vacancy_antifraud,
    find_affirmative_matches,
    has_explicit_no_calls_or_sales,
)
from src.vacancies.models import NormalizedVacancy, compute_vacancy_content_hash
from src.vacancies.router import (
    handle_ban_employer,
    handle_ban_pattern,
    handle_blocklist,
    handle_peek_vacancies,
    handle_test_antifraud,
    handle_unban_rule,
)
from src.vacancies.storage import (
    BlocklistRule,
    InMemoryVacancyStorage,
    set_vacancy_storage,
)


def _make_vac(**kwargs) -> NormalizedVacancy:
    title = kwargs.pop("title", "Специалист поддержки в чате")
    desc = kwargs.pop(
        "description_clean",
        "Работа строго в переписке, без исходящих звонков и без продаж.",
    )
    emp_name = kwargs.pop("employer_name", "ООО ТехноСервис")
    defaults = dict(
        source="hh",
        external_id="vac-1",
        content_hash=compute_vacancy_content_hash(emp_name, title, desc),
        title=title,
        employer_id="emp-1",
        employer_name=emp_name,
        salary_from=50_000,
        salary_to=70_000,
        currency="RUR",
        url="https://hh.ru/vacancy/1",
        description_clean=desc,
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
    )
    defaults.update(kwargs)
    return NormalizedVacancy(**defaults)


def _make_message(user_id: int, username: str = "admin"):
    answers = []

    async def _answer(text: str, **kwargs):
        answers.append((text, kwargs))

    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, username=username, full_name="Test User"),
        answer=_answer,
        bot=None,
    )
    return msg, answers


def _cmd(args: str = ""):
    return SimpleNamespace(args=args)


# 1. Честная чат-поддержка
def test_honest_chat_support_is_clean():
    v = _make_vac(
        title="Специалист поддержки в чате (удалённо)",
        description_clean="Работа строго в переписке, без исходящих звонков и без продаж. График 2/2.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "clean"
    assert res.bait_score == 0
    assert res.has_calls is False
    assert res.has_sales is False
    assert res.is_courier_or_field is False
    assert has_explicit_no_calls_or_sales(v.description_clean) is True


# 2. Подмена «чат -> звонки» сразу rejected (>= 60)
def test_bait_title_chat_body_calls_rejected():
    v = _make_vac(
        title="Специалист чат-поддержки",
        description_clean=(
            "Обязанности: приём входящих звонков от клиентов, работа в IP-телефонии. "
            "Требования: тихое помещение для работы и гарнитура с микрофоном."
        ),
    )
    res = analyze_vacancy_heuristics(v)
    assert res.has_calls is True
    assert "title_chat_body_calls" in res.bait_reasons
    assert res.bait_score >= 60
    assert res.bait_verdict == "rejected"


# 3. Скрытые продажи в саппорте -> suspect (>= 45)
def test_hidden_sales_in_chat_support_is_suspect():
    v = _make_vac(
        title="Оператор чата поддержки",
        description_clean="Консультирование пользователей и допродажи услуг банка, выполнение плана продаж.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.has_sales is True
    assert "hidden_sales_in_non_sales_role" in res.bait_reasons
    assert res.bait_score >= 45
    assert res.bait_verdict == "suspect"


# 4. Честный менеджер по продажам -> clean, но has_calls=True и has_sales=True
def test_honest_b2b_sales_manager_is_clean_with_flags():
    v = _make_vac(
        title="Менеджер по продажам B2B (удалённо)",
        description_clean="Исходящие звонки по холодной базе, выполнение плана продаж, CRM.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "clean"
    assert res.bait_score == 0
    assert res.has_calls is True
    assert res.has_sales is True


# 5. Честный оператор колл-центра -> clean, has_calls=True, has_sales=False
def test_honest_call_center_operator_is_clean():
    v = _make_vac(
        title="Оператор колл-центра (удалённо)",
        description_clean="Приём входящих звонков, нужна гарнитура с микрофоном и стабильный интернет.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "clean"
    assert res.bait_score == 0
    assert res.has_calls is True
    assert res.has_sales is False


# 6. Скрытый курьер -> rejected, is_courier_or_field=True
def test_hidden_courier_is_rejected():
    v = _make_vac(
        title="Удалённый специалист по работе с заказами",
        description_clean="Пешая доставка заказов клиентам по району, выдаётся термокороб.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "rejected"
    assert res.is_courier_or_field is True
    assert res.bait_score >= 70
    assert "courier_or_field" in res.bait_reasons


# 7. Формат FIELD_WORK -> rejected, is_courier_or_field=True
def test_work_format_field_work_rejected():
    v = _make_vac(work_format_ids=["FIELD_WORK"], description_clean="Обычное описание без ключевых слов.")
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "rejected"
    assert res.is_courier_or_field is True
    assert "work_format_field" in res.bait_reasons


# 8. Формат ON_SITE / HYBRID без REMOTE -> rejected
def test_work_format_on_site_without_remote_rejected():
    v_site = _make_vac(work_format_ids=["ON_SITE"], description_clean="Работа в команде поддержки.")
    res_site = analyze_vacancy_heuristics(v_site)
    assert res_site.bait_verdict == "rejected"
    assert "not_remote_work_format" in res_site.bait_reasons

    v_both = _make_vac(work_format_ids=["HYBRID", "REMOTE"], description_clean="Работа в команде поддержки.")
    res_both = analyze_vacancy_heuristics(v_both)
    assert "not_remote_work_format" not in res_both.bait_reasons
    assert res_both.bait_verdict == "clean"


# 9. Скам: OnlyFans-чаттер -> rejected
def test_scam_onlyfans_chatter_rejected():
    v = _make_vac(
        title="Оператор чата",
        description_clean="Переписка от лица модели на OnlyFans, высокий процент, смены 8 часов.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "rejected"
    assert res.bait_score >= 70
    assert "scam_or_mlm_or_webcam" in res.bait_reasons


# 10. Скам: оплата за отзывы и лайки -> rejected
def test_scam_paid_reviews_rejected():
    v = _make_vac(
        title="Подработка онлайн",
        description_clean="Оплата за отзывы и лайки на маркетплейсах, ежедневные выплаты.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "rejected"
    assert "scam_or_mlm_or_webcam" in res.bait_reasons


# 11. Зарплатная аномалия для entry-level -> suspect (>= 30)
def test_salary_anomaly_for_entry_role():
    v = _make_vac(
        title="Специалист поддержки без опыта",
        description_clean="Отвечать на обращения пользователей в системе.",
        salary_from=120_000,
        salary_to=180_000,
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_score >= 30
    assert "salary_anomaly_bait" in res.bait_reasons
    assert res.bait_verdict == "suspect"


# 12. Отсутствие ложного срабатывания для IT с высокой ЗП
def test_no_salary_anomaly_for_senior_it():
    v = _make_vac(
        title="Senior Python разработчик",
        description_clean="Разработка высоконагруженных микросервисов на Python и PostgreSQL.",
        salary_from=250_000,
        salary_to=300_000,
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_verdict == "clean"
    assert "salary_anomaly_bait" not in res.bait_reasons


# 13. Окно отрицания не перепрыгивает через точку
def test_negation_window_stops_at_period():
    v = _make_vac(
        title="Оператор чата поддержки",
        description_clean="Работа без звонков. Обязательны допродажи клиентам.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.has_calls is False
    assert res.has_sales is True
    assert "hidden_sales_in_non_sales_role" in res.bait_reasons

    # Прямая проверка find_affirmative_matches
    assert find_affirmative_matches("без исходящих звонков и обзвонов", [r"\bобзвон\w*"]) == []
    assert find_affirmative_matches("без звонков. Нужны обзвоны", [r"\bобзвон\w*"]) == ["обзвоны"]


# 14. Размытый найм в мессенджер -> suspect (+25)
def test_vague_messenger_recruit_flagged():
    v = _make_vac(
        title="Удалённая работа",
        description_clean="Срочно требуются сотрудники, подробности в телеграм @recruiter_xyz.",
    )
    res = analyze_vacancy_heuristics(v)
    assert res.bait_score >= 25
    assert "vague_messenger_recruit" in res.bait_reasons
    assert res.bait_verdict == "suspect"


# 15. Массовое клонирование и дубликат content_hash
def test_mass_cloning_and_duplicate_hash():
    v = _make_vac(description_clean="Обычное описание вакансии оператора чата.")
    res_clone = analyze_vacancy_heuristics(v, recent_employer_count=10)
    assert res_clone.bait_score >= 40
    assert "mass_hiring_clones" in res_clone.bait_reasons

    res_dup = analyze_vacancy_heuristics(v, is_duplicate_hash=True)
    assert res_dup.bait_score >= 35
    assert "duplicate_content_hash" in res_dup.bait_reasons


# 16. Глобальный блок-лист: employer_id, employer_regex, text_regex
def test_blocklist_rules_instant_reject():
    v = _make_vac(
        employer_id="99999",
        employer_name="ООО Рога и Копыта Телемаркет",
        description_clean="Супер секретная фраза лохотрон2026.",
    )

    r1 = analyze_vacancy_heuristics(v, blocklist_rules=[BlocklistRule("employer_id", "99999")])
    assert r1.bait_score == 100
    assert r1.bait_verdict == "rejected"
    assert r1.bait_reasons == ["blocklist_employer_id"]

    r2 = analyze_vacancy_heuristics(v, blocklist_rules=[BlocklistRule("employer_regex", r"рога\s+и\s+копыта")])
    assert r2.bait_score == 100
    assert r2.bait_verdict == "rejected"
    assert r2.bait_reasons == ["blocklist_employer_regex"]

    r3 = analyze_vacancy_heuristics(v, blocklist_rules=[BlocklistRule("text_regex", r"лохотрон\d+")])
    assert r3.bait_score == 100
    assert r3.bait_verdict == "rejected"
    assert r3.bait_reasons == ["blocklist_text_regex"]


# 17. LLM НЕ вызывается для clean (0) и rejected (70+)
def test_llm_not_called_for_clean_and_rejected():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"choices": []})

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            v_clean = _make_vac()
            res_clean = await evaluate_vacancy_antifraud(
                v_clean,
                client=client,
                llm_api_key="key",
                llm_base_url="https://llm.test/v1",
                llm_model="gpt-test",
                use_llm=True,
            )
            assert res_clean.bait_verdict == "clean"
            assert res_clean.llm_checked is False

            v_rej = _make_vac(description_clean="Пешая доставка заказов, выдаётся термокороб.")
            res_rej = await evaluate_vacancy_antifraud(
                v_rej,
                client=client,
                llm_api_key="key",
                llm_base_url="https://llm.test/v1",
                llm_model="gpt-test",
                use_llm=True,
            )
            assert res_rej.bait_verdict == "rejected"
            assert res_rej.llm_checked is False

    asyncio.run(_run())
    assert len(calls) == 0


# 18. LLM для suspect: is_bait_and_switch=True -> rejected, llm_checked=True
def test_llm_gray_zone_rejects_bait():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        payload = {
            "is_real_remote": True,
            "requires_voice_calls": True,
            "requires_sales": True,
            "is_courier_or_field": False,
            "is_bait_and_switch": True,
            "short_reason": "скрытые холодные продажи",
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]},
        )

    async def _run():
        v = _make_vac(
            title="Оператор чата поддержки",
            description_clean="Работа с входящими обращениями по банкротству физлиц (БФЛ) в CRM.",
        )
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            res = await evaluate_vacancy_antifraud(
                v,
                client=client,
                llm_api_key="key",
                llm_base_url="https://llm.test/v1",
                llm_model="gpt-test",
                use_llm=True,
            )
        assert res.llm_checked is True
        assert res.bait_verdict == "rejected"
        assert res.bait_score >= 75
        assert res.has_calls is True
        assert res.has_sales is True
        assert any(r.startswith("llm:") for r in res.bait_reasons)
        assert v.bait_verdict == "rejected"
        assert v.llm_checked is True

    asyncio.run(_run())
    assert len(calls) == 1


# 19. LLM для suspect: markdown ```json ... ``` с is_bait_and_switch=False -> clean
def test_llm_gray_zone_markdown_json_approves_clean():
    def handler(request: httpx.Request) -> httpx.Response:
        content = (
            "```json\n"
            '{"is_real_remote": true, "requires_voice_calls": false, '
            '"requires_sales": false, "is_courier_or_field": false, '
            '"is_bait_and_switch": false, "short_reason": "честная удалёнка"}\n'
            "```"
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    async def _run():
        v = _make_vac(
            title="Специалист поддержки без опыта",
            description_clean="Ответы на тикеты пользователей в CRM.",
            salary_from=125_000,
            salary_to=160_000,
        )
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            res = await evaluate_vacancy_antifraud(
                v,
                client=client,
                llm_api_key="key",
                llm_base_url="https://llm.test/v1",
                llm_model="gpt-test",
                use_llm=True,
            )
        assert res.llm_checked is True
        assert res.bait_verdict == "clean"
        assert any(r.startswith("llm_ok:") for r in res.bait_reasons)

    asyncio.run(_run())


# 20. LLM fallback при HTTP 500, таймауте и битом JSON
def test_llm_gray_zone_graceful_fallback_on_errors():
    async def _run_case(handler):
        v = _make_vac(
            title="Специалист поддержки без опыта",
            description_clean="Ответы на тикеты пользователей.",
            salary_from=130_000,
            salary_to=170_000,
        )
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            res = await evaluate_vacancy_antifraud(
                v,
                client=client,
                llm_api_key="key",
                llm_base_url="https://llm.test/v1",
                llm_model="gpt-test",
                use_llm=True,
            )
        assert res.bait_verdict == "suspect"
        assert res.llm_checked is False

    asyncio.run(_run_case(lambda req: httpx.Response(500, text="Server Error")))

    def _timeout_handler(req):
        raise httpx.ReadTimeout("timeout")

    asyncio.run(_run_case(_timeout_handler))
    asyncio.run(
        _run_case(
            lambda req: httpx.Response(
                200, json={"choices": [{"message": {"content": "NOT_JSON{{{"}}]}
            )
        )
    )


# 21. InMemoryVacancyStorage: list_blocklist_rules и remove_blocklist_rule
def test_storage_blocklist_list_and_remove():
    async def _run():
        st = InMemoryVacancyStorage()
        await st.init()
        await st.add_blocklist_rule("employer_id", "123", reason="spam", added_by=1)
        await st.add_blocklist_rule("text_regex", "пирамида", reason="scam", added_by=1)

        all_rules = await st.list_blocklist_rules()
        assert len(all_rules) == 2

        emp_rules = await st.list_blocklist_rules(rule_type="employer_id")
        assert len(emp_rules) == 1
        assert emp_rules[0].pattern == "123"
        assert emp_rules[0].reason == "spam"

        assert await st.remove_blocklist_rule("employer_id", "123") is True
        assert await st.remove_blocklist_rule("employer_id", "123") is False
        assert len(await st.list_blocklist_rules()) == 1

    asyncio.run(_run())


# 22. Админ-команды: /ban_employer, /ban_pattern (валидный и кривой regex), /blocklist, /unban_rule
def test_admin_blocklist_commands_and_invalid_regex(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 777)

    async def _run():
        st = InMemoryVacancyStorage()
        await st.init()
        set_vacancy_storage(st)
        try:
            msg, answers = _make_message(777)

            await handle_ban_employer(msg, _cmd("555 спам-колл-центр"))
            assert "555" in answers[-1][0]

            # Невалидный regex должен быть отклонён
            await handle_ban_pattern(msg, _cmd("text_regex [unclosed("))
            assert "Ошибка синтаксиса regex" in answers[-1][0]
            assert len(await st.list_blocklist_rules("text_regex")) == 0

            # Валидный regex добавляется
            await handle_ban_pattern(msg, _cmd("text_regex crypto\\s+arb"))
            assert "добавлено" in answers[-1][0]

            await handle_blocklist(msg)
            bl_text = answers[-1][0]
            assert "555" in bl_text
            assert "crypto\\s+arb" in bl_text

            await handle_unban_rule(msg, _cmd("employer_id 555"))
            assert "удалено" in answers[-1][0]
            assert await st.list_blocklist_rules("employer_id") == []
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


# 23. Админ-команда /test_antifraud (с разделителем '|' и без него)
def test_admin_test_antifraud_command(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 777)
    monkeypatch.setattr(settings, "LLM_API_KEY", "")

    async def _run():
        st = InMemoryVacancyStorage()
        await st.init()
        set_vacancy_storage(st)
        try:
            msg, answers = _make_message(777)
            await handle_test_antifraud(
                msg,
                _cmd("Специалист чат-поддержки | Приём входящих звонков, IP-телефония и гарнитура с микрофоном"),
            )
            out = answers[-1][0]
            assert "🚫 rejected" in out
            assert "title_chat_body_calls" in out
            assert "📞 звонки: да" in out

            # Без '|' — всё идёт в описание
            await handle_test_antifraud(msg, _cmd("Пешая доставка заказов, выдаётся термокороб"))
            out2 = answers[-1][0]
            assert "🚫 rejected" in out2
            assert "🚚 разъезды/курьер: да" in out2
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


# 24. ACL-проверка: не-админ не получает ответа от новых админ-команд
def test_non_admin_blocked_from_stage3_commands(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 777)

    async def _run():
        st = InMemoryVacancyStorage()
        await st.init()
        set_vacancy_storage(st)
        try:
            msg, answers = _make_message(12345, username="intruder")
            await handle_ban_employer(msg, _cmd("555"))
            await handle_ban_pattern(msg, _cmd("text_regex scam"))
            await handle_unban_rule(msg, _cmd("employer_id 555"))
            await handle_blocklist(msg)
            await handle_test_antifraud(msg, _cmd("Тест | Описание"))
            assert answers == []
            assert await st.list_blocklist_rules() == []
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


# 25. Обновлённый /peek_vacancies показывает бейджи анти-развода и статистику clean/suspect/rejected
def test_peek_vacancies_shows_antifraud_badges_and_summary(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 777)
    monkeypatch.setattr(settings, "VACANCY_TG_CHANNELS", "")

    sample_vacs = [
        _make_vac(
            external_id="1",
            title="Специалист поддержки в чате",
            description_clean="Работа строго в переписке, без звонков и без продаж.",
        ),
        _make_vac(
            external_id="2",
            title="Оператор чата поддержки",
            description_clean="Консультирование и допродажи услуг банка.",
        ),
        _make_vac(
            external_id="3",
            title="Специалист чат-поддержки",
            description_clean="Приём входящих звонков, IP-телефония.",
        ),
    ]

    async def _fake_fetch_hh(**kwargs):
        stats_out = kwargs.get("stats_out")
        if stats_out is not None:
            stats_out.update({"raw_count": 3, "fetched_count": 3, "detail_fallbacks": 0, "errors": []})
        return list(sample_vacs)

    monkeypatch.setattr("src.vacancies.router.fetch_hh_remote_vacancies", _fake_fetch_hh)

    async def _run():
        st = InMemoryVacancyStorage()
        await st.init()
        set_vacancy_storage(st)
        try:
            msg, answers = _make_message(777)
            await handle_peek_vacancies(msg, _cmd("hh"))
            assert len(answers) == 1
            text = answers[0][0]
            assert "✅ clean 1" in text
            assert "⚠️ suspect 1" in text
            assert "🚫 rejected 1" in text
            assert "🛡 ✅ clean (0)" in text
            assert "🛡 ⚠️ suspect (45)" in text
            assert "🛡 🚫 rejected (60)" in text
            assert "title_chat_body_calls" in text
            assert "📞" in text
            assert "💼" in text
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())
