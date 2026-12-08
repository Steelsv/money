import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.filters import CommandObject
from fastapi.testclient import TestClient

from src.bot import app
from src.config import settings
from src.vacancies.router import (
    VacAccessCB,
    handle_grant,
    handle_jobs,
    handle_reg_mode,
    handle_revoke,
    handle_vac_access_callback,
    handle_vac_users,
)
from src.vacancies.storage import (
    SCHEMA_PATH,
    InMemoryVacancyStorage,
    set_vacancy_storage,
)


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


def _make_callback(user, bot=None, text="Заявка"):
    cb = SimpleNamespace()
    cb.from_user = user
    cb.bot = bot or SimpleNamespace(send_message=AsyncMock())
    cb.message = SimpleNamespace(
        text=text,
        html_text=text,
        edit_text=AsyncMock(),
    )
    cb.answer = AsyncMock()
    return cb


def _cmd(name: str, args: str | None = None) -> CommandObject:
    return CommandObject(prefix="/", command=name, args=args)


def test_schema_sql_contains_all_seven_tables():
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    expected_tables = [
        "vac_system_settings",
        "vac_users",
        "vac_access_invites",
        "vac_user_filters",
        "vac_vacancies",
        "vac_deliveries",
        "vac_global_blocklist",
    ]
    for table in expected_tables:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "ON CONFLICT (key) DO NOTHING" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_vac_content_hash" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_vac_employer_recent" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_vac_deliveries_pending" in sql


def test_invite_only_pending_and_no_duplicate_admin_notification(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        bot_mock = SimpleNamespace(send_message=AsyncMock())
        user = _make_user(2002, username="NewUser", full_name="Ivan <script>")

        msg1 = _make_message(user, bot=bot_mock)
        await handle_jobs(msg1)

        stored = await storage.get_user(2002)
        assert stored is not None
        assert stored.access_status == "pending"
        assert stored.admin_notified is True
        assert bot_mock.send_message.await_count == 1
        call_kwargs = bot_mock.send_message.await_args.kwargs
        assert call_kwargs["chat_id"] == 1001
        assert "&lt;script&gt;" in call_kwargs["text"]
        assert call_kwargs["reply_markup"] is not None

        # Second /jobs must NOT send a duplicate notification to admin
        msg2 = _make_message(user, bot=bot_mock)
        await handle_jobs(msg2)
        assert bot_mock.send_message.await_count == 1
        assert "по приглашению" in msg2.answer.await_args.args[0]

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_pre_grant_username_invite_auto_approves_and_consumes_invite(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        admin = _make_user(1001, username="admin", full_name="Admin")
        admin_msg = _make_message(admin)
        await handle_grant(admin_msg, _cmd("grant", "@TestUser"))

        invites = await storage.list_invites()
        assert len(invites) == 1
        assert invites[0]["username"] == "testuser"

        user = _make_user(3003, username="testuser", full_name="Test User")
        user_msg = _make_message(user)
        await handle_jobs(user_msg)

        stored = await storage.get_user(3003)
        assert stored is not None
        assert stored.access_status == "approved"
        assert await storage.list_invites() == []
        assert await storage.get_user_filter(3003) is not None
        assert "активен" in user_msg.answer.await_args.args[0]

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_grant_and_revoke_by_user_id(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        admin = _make_user(1001, username="admin", full_name="Admin")
        bot_mock = SimpleNamespace(send_message=AsyncMock())

        grant_msg = _make_message(admin, bot=bot_mock)
        await handle_grant(grant_msg, _cmd("grant", "999888"))

        user = await storage.get_user(999888)
        assert user is not None
        assert user.access_status == "approved"
        assert await storage.get_user_filter(999888) is not None
        assert bot_mock.send_message.await_count == 1
        assert bot_mock.send_message.await_args.kwargs["chat_id"] == 999888

        revoke_msg = _make_message(admin, bot=bot_mock)
        await handle_revoke(revoke_msg, _cmd("revoke", "999888"))

        user_after = await storage.get_user(999888)
        assert user_after is not None
        assert user_after.access_status == "banned"

        # Banned user calling /jobs sees restricted message
        banned_msg = _make_message(_make_user(999888, username="u999888"))
        await handle_jobs(banned_msg)
        assert "ограничен" in banned_msg.answer.await_args.args[0]

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_reg_mode_open_auto_approves_new_user(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        admin = _make_user(1001, username="admin", full_name="Admin")
        admin_msg = _make_message(admin)
        await handle_reg_mode(admin_msg, _cmd("reg_mode", "open"))
        assert await storage.get_setting("registration_mode") == "open"

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        new_user = _make_user(4004, username="openuser", full_name="Open User")
        user_msg = _make_message(new_user, bot=bot_mock)
        await handle_jobs(user_msg)

        stored = await storage.get_user(4004)
        assert stored is not None
        assert stored.access_status == "approved"
        assert bot_mock.send_message.await_count == 0
        assert "активен" in user_msg.answer.await_args.args[0]

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_acl_blocks_non_admin_commands_and_callbacks(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        outsider = _make_user(7777, username="hacker", full_name="Outsider")

        msg_grant = _make_message(outsider)
        await handle_grant(msg_grant, _cmd("grant", "5555"))
        assert msg_grant.answer.await_count == 0
        assert await storage.get_user(5555) is None

        msg_revoke = _make_message(outsider)
        await handle_revoke(msg_revoke, _cmd("revoke", "5555"))
        assert msg_revoke.answer.await_count == 0

        msg_mode = _make_message(outsider)
        await handle_reg_mode(msg_mode, _cmd("reg_mode", "open"))
        assert msg_mode.answer.await_count == 0
        assert await storage.get_setting("registration_mode") == "invite_only"

        msg_users = _make_message(outsider)
        await handle_vac_users(msg_users)
        assert msg_users.answer.await_count == 0

        await storage.upsert_user(5555, username="pendinguser", access_status="pending")
        cb = _make_callback(outsider)
        await handle_vac_access_callback(cb, VacAccessCB(action="approve", user_id=5555))
        assert (await storage.get_user(5555)).access_status == "pending"
        assert cb.message.edit_text.await_count == 0
        assert cb.answer.await_count == 1
        assert cb.answer.await_args.kwargs.get("show_alert") is True

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_admin_callback_approve_and_reject(monkeypatch):
    storage = InMemoryVacancyStorage()
    set_vacancy_storage(storage)
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)

    async def _run():
        admin = _make_user(1001, username="admin", full_name="Admin")
        await storage.upsert_user(6001, username="u1", full_name="User One", access_status="pending")
        await storage.upsert_user(6002, username="u2", full_name="User Two", access_status="pending")

        bot_approve = SimpleNamespace(send_message=AsyncMock())
        cb_approve = _make_callback(admin, bot=bot_approve, text="Заявка 6001")
        await handle_vac_access_callback(cb_approve, VacAccessCB(action="approve", user_id=6001))

        assert (await storage.get_user(6001)).access_status == "approved"
        assert await storage.get_user_filter(6001) is not None
        assert "✅ Одобрен" in cb_approve.message.edit_text.await_args.args[0]
        assert bot_approve.send_message.await_count == 1
        assert bot_approve.send_message.await_args.kwargs["chat_id"] == 6001

        bot_reject = SimpleNamespace(send_message=AsyncMock())
        cb_reject = _make_callback(admin, bot=bot_reject, text="Заявка 6002")
        await handle_vac_access_callback(cb_reject, VacAccessCB(action="reject", user_id=6002))

        assert (await storage.get_user(6002)).access_status == "banned"
        assert "❌ Отклонён" in cb_reject.message.edit_text.await_args.args[0]
        assert bot_reject.send_message.await_count == 0

    try:
        asyncio.run(_run())
    finally:
        set_vacancy_storage(None)


def test_existing_app_health_safe_when_vacancy_module_disabled(monkeypatch):
    monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", False)
    monkeypatch.setattr(settings, "DATABASE_URL", None)
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
