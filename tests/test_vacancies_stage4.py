import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import CommandObject
from aiogram.methods import SendMessage
import httpx

from src.config import settings
from src.vacancies.dispatcher import (
    VacReportCB,
    dispatch_pending_deliveries,
    is_in_quiet_hours,
)
from src.vacancies.matcher import match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy, compute_vacancy_content_hash
from src.vacancies.router import (
    VacAdminModCB,
    VacSettingsCB,
    handle_jobs,
    handle_vac_admin_mod_callback,
    handle_vac_exclude,
    handle_vac_include,
    handle_vac_report_callback,
    handle_vac_run_now,
    handle_vac_settings_callback,
    handle_vac_status,
)
from src.vacancies.storage import (
    InMemoryVacancyStorage,
    VacUser,
    VacUserFilter,
    set_vacancy_storage,
)
from src.vacancies.worker import VACANCY_STATS, run_vacancy_ingest_cycle


def _make_user(user_id: int, username: str | None = None, full_name: str = "Test User"):
    return SimpleNamespace(
        id=user_id,
        username=username,
        full_name=full_name,
        first_name=full_name.split()[0] if full_name else "Test",
        last_name=None,
    )


def _make_message(user, bot=None):
    msg = SimpleNamespace()
    msg.from_user = user
    msg.bot = bot or SimpleNamespace(send_message=AsyncMock())
    msg.answer = AsyncMock()
    return msg


def _make_callback(user, bot=None, text="Карточка"):
    cb = SimpleNamespace()
    cb.from_user = user
    cb.bot = bot or SimpleNamespace(send_message=AsyncMock())
    cb.message = SimpleNamespace(
        text=text,
        html_text=text,
        edit_text=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )
    cb.answer = AsyncMock()
    return cb


def _cmd(name: str, args: str | None = None) -> CommandObject:
    return CommandObject(prefix="/", command=name, args=args)


def _make_vacancy(**overrides) -> NormalizedVacancy:
    defaults = dict(
        source="hh",
        external_id="1001",
        content_hash=compute_vacancy_content_hash("Acme", "Оператор чата", "Поддержка клиентов в чате"),
        title="Оператор чат-поддержки",
        employer_id="emp_1",
        employer_name="Acme SaaS",
        salary_from=55_000,
        salary_to=65_000,
        currency="RUR",
        city_or_region="Челябинск",
        url="https://hh.ru/vacancy/1001",
        description_clean="Ответы клиентам в письменном чате, без звонков и без продаж.",
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
        has_calls=False,
        has_sales=False,
        is_courier_or_field=False,
        bait_score=0,
        bait_verdict="clean",
        bait_reasons=[],
    )
    defaults.update(overrides)
    return NormalizedVacancy(**defaults)


def _chelyabinsk_user_and_filter(**filter_overrides):
    user = VacUser(
        telegram_id=5001,
        username="chel_user",
        access_status="approved",
        is_active=True,
        tz_offset_hours=5,
        quiet_start_hour=23,
        quiet_end_hour=8,
    )
    f_defaults = dict(
        user_id=5001,
        categories=["support_chat"],
        include_keywords=[],
        exclude_keywords=[],
        min_salary_rub=45_000,
        include_no_salary=True,
        strict_remote_only=True,
        no_calls=True,
        no_sales=True,
        no_experience_only=False,
        min_quality_score=0,
    )
    f_defaults.update(filter_overrides)
    return user, VacUserFilter(**f_defaults)


# ---------------- 1. Matcher tests ----------------

def test_matcher_chelyabinsk_chat_support_clean_55k_matches():
    user, ufilter = _chelyabinsk_user_and_filter()
    vac = _make_vacancy(salary_from=55_000, salary_to=None)
    assert match_vacancy_for_user(vac, user, ufilter) is True


def test_matcher_no_salary_respects_include_no_salary_flag():
    vac = _make_vacancy(salary_from=None, salary_to=None)

    user1, f_yes = _chelyabinsk_user_and_filter(include_no_salary=True)
    assert match_vacancy_for_user(vac, user1, f_yes) is True

    user2, f_no = _chelyabinsk_user_and_filter(include_no_salary=False)
    assert match_vacancy_for_user(vac, user2, f_no) is False


def test_matcher_rejects_below_min_salary():
    user, ufilter = _chelyabinsk_user_and_filter(min_salary_rub=45_000)
    vac = _make_vacancy(salary_from=25_000, salary_to=30_000)
    assert match_vacancy_for_user(vac, user, ufilter) is False


def test_matcher_rejects_calls_when_no_calls_enabled():
    user, ufilter = _chelyabinsk_user_and_filter(no_calls=True)
    vac = _make_vacancy(has_calls=True)
    assert match_vacancy_for_user(vac, user, ufilter) is False


def test_matcher_rejects_suspect_and_rejected_verdicts():
    user, ufilter = _chelyabinsk_user_and_filter()
    assert match_vacancy_for_user(_make_vacancy(bait_verdict="suspect"), user, ufilter) is False
    assert match_vacancy_for_user(_make_vacancy(bait_verdict="rejected"), user, ufilter) is False
    assert match_vacancy_for_user(_make_vacancy(bait_verdict="raw"), user, ufilter) is False


def test_matcher_exclude_keywords_blocks_match():
    user, ufilter = _chelyabinsk_user_and_filter(exclude_keywords=["банк", "микрозайм"])
    vac = _make_vacancy(employer_name="Альфа-Банк Поддержка")
    assert match_vacancy_for_user(vac, user, ufilter) is False


def test_matcher_include_keywords_matches_even_if_category_differs():
    user, ufilter = _chelyabinsk_user_and_filter(
        categories=["support_chat"],
        include_keywords=["notion"],
    )
    vac = _make_vacancy(
        title="Личный ассистент в Notion",
        categories=["assistant"],
        description_clean="Ведение базы знаний в Notion удалённо.",
    )
    assert match_vacancy_for_user(vac, user, ufilter) is True


def test_matcher_empty_categories_and_keywords_accepts_all_clean():
    user, ufilter = _chelyabinsk_user_and_filter(
        categories=[],
        include_keywords=[],
        min_salary_rub=0,
    )
    vac = _make_vacancy(categories=["it"], title="Junior QA", salary_from=None, salary_to=None)
    assert match_vacancy_for_user(vac, user, ufilter) is True


# ---------------- 2. Quiet hours tests ----------------

def test_quiet_hours_chelyabinsk_overnight_boundaries():
    # tz=+5, quiet 23:00..08:00
    assert is_in_quiet_hours(datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc), 5, 23, 8) is True   # 00:00
    assert is_in_quiet_hours(datetime(2026, 6, 1, 2, 30, tzinfo=timezone.utc), 5, 23, 8) is True   # 07:30
    assert is_in_quiet_hours(datetime(2026, 6, 1, 3, 0, tzinfo=timezone.utc), 5, 23, 8) is False   # 08:00
    assert is_in_quiet_hours(datetime(2026, 6, 1, 17, 59, tzinfo=timezone.utc), 5, 23, 8) is False  # 22:59


def test_quiet_hours_disabled_returns_false():
    assert is_in_quiet_hours(datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc), 5, None, None) is False


# ---------------- 3. DM dispatcher tests ----------------

def test_dispatcher_sends_escaped_html_and_buttons():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(5001, username="u1", access_status="approved")
        await storage.update_user_settings(5001, tz_offset_hours=5, quiet_start_hour=23, quiet_end_hour=8)
        vac = _make_vacancy(
            title="Оператор <script>чата</script>",
            employer_name="ООО <Тест>",
            url="https://hh.ru/vacancy/777",
        )
        saved = await storage.save_vacancies_returning([vac])
        vac_id = saved[0][0]
        await storage.enqueue_deliveries([(5001, vac_id)])

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        # 10:00 UTC = 15:00 Chelyabinsk (not quiet)
        stats = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            now_utc=datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )
        assert stats == {
            "sent": 1,
            "failed": 0,
            "blocked": 0,
            "quiet_deferred": 0,
            "limit_deferred": 0,
        }
        assert bot_mock.send_message.await_count == 1
        kwargs = bot_mock.send_message.await_args.kwargs
        assert "&lt;script&gt;" in kwargs["text"]
        assert "&lt;Тест&gt;" in kwargs["text"]
        kb = kwargs["reply_markup"]
        all_buttons = [btn for row in kb.inline_keyboard for btn in row]
        assert len(all_buttons) == 1
        assert "Открыть вакансию" in all_buttons[0].text
        assert (all_buttons[0].callback_data or "").startswith("vac_crd:expand:")
        assert await storage.fetch_pending_deliveries() == []

    asyncio.run(_run())


def test_dispatcher_defers_during_quiet_hours():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(5001, username="u1", access_status="approved")
        await storage.update_user_settings(5001, tz_offset_hours=5, quiet_start_hour=23, quiet_end_hour=8)
        saved = await storage.save_vacancies_returning([_make_vacancy()])
        await storage.enqueue_deliveries([(5001, saved[0][0])])

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        # 19:00 UTC = 00:00 Chelyabinsk (quiet)
        stats = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            now_utc=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc),
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )
        assert stats["quiet_deferred"] == 1
        assert stats["sent"] == 0
        assert bot_mock.send_message.await_count == 0
        # Still pending for morning delivery
        assert len(await storage.fetch_pending_deliveries()) == 1

    asyncio.run(_run())


def test_dispatcher_forbidden_deactivates_user():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(5002, username="blocked_u", access_status="approved")
        await storage.update_user_settings(5002, quiet_start_hour=None, quiet_end_hour=None)
        saved = await storage.save_vacancies_returning([_make_vacancy()])
        await storage.enqueue_deliveries([(5002, saved[0][0])])

        err = TelegramForbiddenError(
            method=SendMessage(chat_id=5002, text="hi"),
            message="Forbidden: bot was blocked by the user",
        )
        bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=err))
        stats = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )
        assert stats["blocked"] == 1
        assert stats["sent"] == 0
        user = await storage.get_user(5002)
        assert user is not None and user.is_active is False
        assert await storage.fetch_pending_deliveries() == []

    asyncio.run(_run())


def test_dispatcher_retry_after_retries_once_and_succeeds(monkeypatch):
    monkeypatch.setattr("src.vacancies.dispatcher.asyncio.sleep", AsyncMock())

    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(5003, username="retry_u", access_status="approved")
        await storage.update_user_settings(5003, quiet_start_hour=None, quiet_end_hour=None)
        saved = await storage.save_vacancies_returning([_make_vacancy()])
        await storage.enqueue_deliveries([(5003, saved[0][0])])

        retry_err = TelegramRetryAfter(
            method=SendMessage(chat_id=5003, text="hi"),
            message="Flood control",
            retry_after=1,
        )
        bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=[retry_err, SimpleNamespace(message_id=1)]))
        stats = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )
        assert stats["sent"] == 1
        assert stats["failed"] == 0
        assert bot_mock.send_message.await_count == 2

    asyncio.run(_run())


# ---------------- 4. End-to-End ingest + dispatch pipeline ----------------

def test_e2e_ingest_and_dispatch_two_users_no_duplicates():
    search_payload = {
        "items": [
            {
                "id": "hh_clean_chat",
                "name": "Оператор чат-поддержки",
                "employer": {"id": "e1", "name": "GoodCloud"},
                "salary": {"from": 55000, "to": 65000, "currency": "RUR"},
                "area": {"name": "Москва"},
                "work_format": [{"id": "REMOTE"}],
                "alternate_url": "https://hh.ru/vacancy/hh_clean_chat",
                "published_at": "2026-06-01T10:00:00+0300",
            },
            {
                "id": "hh_bait_calls",
                "name": "Оператор чата без звонков",
                "employer": {"id": "e2", "name": "ShadyCall"},
                "salary": {"from": 70000, "to": 90000, "currency": "RUR"},
                "area": {"name": "Москва"},
                "work_format": [{"id": "REMOTE"}],
                "alternate_url": "https://hh.ru/vacancy/hh_bait_calls",
                "published_at": "2026-06-01T10:05:00+0300",
            },
            {
                "id": "hh_honest_sales",
                "name": "Менеджер по продажам B2B",
                "employer": {"id": "e3", "name": "HonestB2B"},
                "salary": {"from": 80000, "to": 120000, "currency": "RUR"},
                "area": {"name": "Санкт-Петербург"},
                "work_format": [{"id": "REMOTE"}],
                "alternate_url": "https://hh.ru/vacancy/hh_honest_sales",
                "published_at": "2026-06-01T10:10:00+0300",
            },
        ]
    }
    details_map = {
        "hh_clean_chat": {
            "id": "hh_clean_chat",
            "name": "Оператор чат-поддержки",
            "employer": {"id": "e1", "name": "GoodCloud"},
            "salary": {"from": 55000, "to": 65000, "currency": "RUR"},
            "area": {"name": "Москва"},
            "work_format": [{"id": "REMOTE"}],
            "alternate_url": "https://hh.ru/vacancy/hh_clean_chat",
            "description": (
                "<p>Удалённая поддержка пользователей сервиса в чате и по email. "
                "Строго без звонков и без продаж, оклад + премия, официальное оформление.</p>"
            ),
        },
        "hh_bait_calls": {
            "id": "hh_bait_calls",
            "name": "Оператор чата без звонков",
            "employer": {"id": "e2", "name": "ShadyCall"},
            "salary": {"from": 70000, "to": 90000, "currency": "RUR"},
            "area": {"name": "Москва"},
            "work_format": [{"id": "REMOTE"}],
            "alternate_url": "https://hh.ru/vacancy/hh_bait_calls",
            "description": (
                "<p>Требуются исходящие звонки по тёплой и холодной базе клиентов, "
                "телефонные переговоры в IP-телефонии и выполнение плана продаж.</p>"
            ),
        },
        "hh_honest_sales": {
            "id": "hh_honest_sales",
            "name": "Менеджер по продажам B2B",
            "employer": {"id": "e3", "name": "HonestB2B"},
            "salary": {"from": 80000, "to": 120000, "currency": "RUR"},
            "area": {"name": "Санкт-Петербург"},
            "work_format": [{"id": "REMOTE"}],
            "alternate_url": "https://hh.ru/vacancy/hh_honest_sales",
            "description": (
                "<p>Удалённые B2B-продажи корпоративным клиентам: проведение презентаций, "
                "сопровождение сделок в CRM, работа с входящими заявками и переговорами.</p>"
            ),
        },
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/vacancies":
            return httpx.Response(200, json=search_payload)
        for vid, payload in details_map.items():
            if request.url.path == f"/vacancies/{vid}":
                return httpx.Response(200, json=payload)
        return httpx.Response(404)

    async def _run():
        storage = InMemoryVacancyStorage()
        # User A: chat-support, no calls, no sales
        await storage.upsert_user(7001, username="user_a", access_status="approved")
        await storage.update_user_settings(7001, quiet_start_hour=None, quiet_end_hour=None)
        await storage.update_user_filter(
            7001,
            categories=["support_chat"],
            no_calls=True,
            no_sales=True,
            no_experience_only=False,
            min_quality_score=0,
        )
        # User B: sales, allows calls & sales
        await storage.upsert_user(7002, username="user_b", access_status="approved")
        await storage.update_user_settings(7002, quiet_start_hour=None, quiet_end_hour=None)
        await storage.update_user_filter(
            7002,
            categories=["sales"],
            no_calls=False,
            no_sales=False,
            no_experience_only=False,
            min_quality_score=0,
        )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            summary1 = await run_vacancy_ingest_cycle(
                storage,
                client=client,
                hh_user_agent="TestAgent/1.0",
                detail_delay_sec=0.0,
            )
            assert summary1["saved_new"] == 3
            assert summary1["rejected"] == 1
            assert summary1["clean"] == 2
            assert summary1["enqueued"] == 2

            sent_by_user: dict[int, list[str]] = {7001: [], 7002: []}

            async def _fake_send(chat_id, text, **kwargs):
                sent_by_user[chat_id].append(text)

            bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=_fake_send))
            d_stats = await dispatch_pending_deliveries(
                bot_mock,
                storage,
                global_delay_sec=0.0,
                per_user_delay_sec=0.0,
            )
            assert d_stats["sent"] == 2
            assert len(sent_by_user[7001]) == 1
            assert "Оператор чат-поддержки" in sent_by_user[7001][0]
            assert len(sent_by_user[7002]) == 1
            assert "Менеджер по продажам B2B" in sent_by_user[7002][0]

            # Second run must create zero duplicates and zero new deliveries
            summary2 = await run_vacancy_ingest_cycle(
                storage,
                client=client,
                hh_user_agent="TestAgent/1.0",
                detail_delay_sec=0.0,
            )
            assert summary2["saved_new"] == 0
            assert summary2["enqueued"] == 0

    asyncio.run(_run())


# ---------------- 5. Inline settings, keywords, report & admin moderation ----------------

def test_inline_settings_callbacks_and_pause(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        await storage.upsert_user(8001, username="cfg_user", access_status="approved")
        await storage.ensure_default_filter(8001)
        u = _make_user(8001, username="cfg_user")

        # Open /jobs menu
        msg = _make_message(u)
        await handle_jobs(msg)
        assert msg.answer.await_args.kwargs["reply_markup"] is not None

        # Toggle category support_chat (starts in default categories -> removed on first toggle, added back on second)
        cb = _make_callback(u)
        await handle_vac_settings_callback(cb, VacSettingsCB(action="toggle_cat", value="support_chat"))
        assert "support_chat" not in (await storage.get_user_filter(8001)).categories
        await handle_vac_settings_callback(cb, VacSettingsCB(action="toggle_cat", value="support_chat"))
        assert "support_chat" in (await storage.get_user_filter(8001)).categories

        # Toggle anti-filter no_calls -> False
        await handle_vac_settings_callback(cb, VacSettingsCB(action="toggle_anti", value="no_calls"))
        assert (await storage.get_user_filter(8001)).no_calls is False

        # Set min salary 60000
        await handle_vac_settings_callback(cb, VacSettingsCB(action="set_salary", value="60000"))
        assert (await storage.get_user_filter(8001)).min_salary_rub == 60_000

        # Set timezone UTC+5 (Chelyabinsk)
        await handle_vac_settings_callback(cb, VacSettingsCB(action="set_tz", value="5"))
        assert (await storage.get_user(8001)).tz_offset_hours == 5

        # Cycle quiet hours: (23,8) -> (22,7) -> (None,None) -> (23,8)
        await handle_vac_settings_callback(cb, VacSettingsCB(action="cycle_quiet"))
        u_db = await storage.get_user(8001)
        assert (u_db.quiet_start_hour, u_db.quiet_end_hour) == (22, 7)

        await handle_vac_settings_callback(cb, VacSettingsCB(action="cycle_quiet"))
        u_db = await storage.get_user(8001)
        assert (u_db.quiet_start_hour, u_db.quiet_end_hour) == (None, None)

        # Toggle active -> paused
        await handle_vac_settings_callback(cb, VacSettingsCB(action="toggle_active"))
        assert (await storage.get_user(8001)).is_active is False

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_vac_include_and_exclude_commands(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

    async def _run():
        await storage.upsert_user(8002, username="kw_user", access_status="approved")
        await storage.ensure_default_filter(8002)
        u = _make_user(8002, username="kw_user")

        m1 = _make_message(u)
        await handle_vac_include(m1, _cmd("vac_include", "Python, Чат-поддержка, python"))
        assert (await storage.get_user_filter(8002)).include_keywords == ["python", "чат-поддержка"]

        m2 = _make_message(u)
        await handle_vac_include(m2, _cmd("vac_include", "clear"))
        assert (await storage.get_user_filter(8002)).include_keywords == []

        m3 = _make_message(u)
        await handle_vac_exclude(m3, _cmd("vac_exclude", "Банк, Обзвон"))
        assert (await storage.get_user_filter(8002)).exclude_keywords == ["банк", "обзвон"]

        m4 = _make_message(u)
        await handle_vac_exclude(m4, _cmd("vac_exclude", "clear"))
        assert (await storage.get_user_filter(8002)).exclude_keywords == []

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_report_callback_notifies_admin_and_admin_bans_employer(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        await storage.upsert_user(8003, username="reporter", access_status="approved")
        saved = await storage.save_vacancies_returning(
            [_make_vacancy(external_id="rep_1", employer_id="bad_emp_42", employer_name="ScamCorp")]
        )
        vac_id = saved[0][0]
        await storage.enqueue_deliveries([(8003, vac_id)])
        pending = await storage.fetch_pending_deliveries()
        delivery_id = pending[0].delivery_id

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        cb_user = _make_callback(_make_user(8003, username="reporter"), bot=bot_mock)
        await handle_vac_report_callback(
            cb_user,
            VacReportCB(delivery_id=delivery_id, vacancy_id=vac_id),
        )

        assert storage._deliveries[delivery_id]["user_feedback"] == "report_scam"
        assert cb_user.message.edit_reply_markup.await_count == 1
        assert bot_mock.send_message.await_count == 1
        admin_kwargs = bot_mock.send_message.await_args.kwargs
        assert admin_kwargs["chat_id"] == 1001
        assert "ScamCorp" in admin_kwargs["text"]
        assert "bad_emp_42" in admin_kwargs["text"]

        # Admin clicks ban_emp
        cb_admin = _make_callback(_make_user(1001, username="admin"), text=admin_kwargs["text"])
        await handle_vac_admin_mod_callback(
            cb_admin,
            VacAdminModCB(action="ban_emp", vacancy_id=vac_id),
        )
        blocked_ids = await storage.get_blocked_employer_ids()
        assert "bad_emp_42" in blocked_ids
        assert "блок-лист" in cb_admin.message.edit_text.await_args.args[0]

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_admin_acl_blocks_non_admin_for_mod_status_and_run_now(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        non_admin = _make_user(9999, username="intruder")

        cb = _make_callback(non_admin)
        await handle_vac_admin_mod_callback(cb, VacAdminModCB(action="ban_emp", vacancy_id=1))
        assert cb.answer.await_args.kwargs.get("show_alert") is True
        assert cb.message.edit_text.await_count == 0

        m_status = _make_message(non_admin)
        await handle_vac_status(m_status)
        assert m_status.answer.await_count == 0

        m_run = _make_message(non_admin)
        await handle_vac_run_now(m_run)
        assert m_run.answer.await_count == 0

        # Admin succeeds on /vac_status
        admin_msg = _make_message(_make_user(1001, username="admin"))
        await handle_vac_status(admin_msg)
        assert admin_msg.answer.await_count == 1
        assert "Телеметрия модуля вакансий" in admin_msg.answer.await_args.args[0]

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_vac_run_now_admin_executes_ingest_and_dispatch(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    fake_ingest = AsyncMock(
        return_value={"saved_new": 3, "clean": 2, "enqueued": 2}
    )
    fake_dispatch = AsyncMock(
        return_value={"sent": 1, "failed": 0, "blocked": 0, "quiet_deferred": 1}
    )
    monkeypatch.setattr("src.vacancies.router.run_vacancy_ingest_cycle", fake_ingest)
    monkeypatch.setattr("src.vacancies.router.dispatch_pending_deliveries", fake_dispatch)

    async def _run():
        admin_msg = _make_message(_make_user(1001, username="admin"))
        await handle_vac_run_now(admin_msg)
        assert fake_ingest.await_count == 1
        assert fake_dispatch.await_count == 1
        reply = admin_msg.answer.await_args.args[0]
        assert "new: <b>3</b>" in reply
        assert "sent: <b>1</b>" in reply
        assert "quiet_deferred: <b>1</b>" in reply

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


# ---------------- 6. Cleanup old vacancies ----------------

def test_cleanup_old_vacancies_deletes_expired_and_keeps_fresh():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.upsert_user(8010, username="u10", access_status="approved")
        v_old = _make_vacancy(external_id="old_1")
        v_fresh = _make_vacancy(external_id="fresh_1")
        saved = await storage.save_vacancies_returning([v_old, v_fresh])
        old_id, fresh_id = saved[0][0], saved[1][0]

        # Backdate old vacancy to 45 days ago
        old_ts = datetime.now(timezone.utc) - timedelta(days=45)
        storage._vacancies_by_id[old_id] = (v_old, old_ts)
        storage._vacancies[(v_old.source, v_old.external_id)] = (v_old, old_ts)

        await storage.enqueue_deliveries([(8010, old_id), (8010, fresh_id)])

        deleted = await storage.cleanup_old_vacancies(retention_days=30)
        assert deleted == 1
        assert await storage.get_vacancy_by_id(old_id) is None
        assert await storage.get_vacancy_by_id(fresh_id) is not None
        # Cascade removed old delivery, fresh delivery remains
        pending = await storage.fetch_pending_deliveries()
        assert len(pending) == 1
        assert pending[0].vacancy_id == fresh_id

    asyncio.run(_run())
