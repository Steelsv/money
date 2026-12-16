from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
import httpx

from src.config import settings
from src.ui_icons import (
    ICONS,
    btn,
    ico,
    safe_send_message,
    strip_custom_emoji_html,
    strip_custom_emoji_markup,
)
from src.vacancies.access import evaluate_user_access
from src.vacancies.antifraud import analyze_vacancy_heuristics
from src.vacancies.dispatcher import (
    build_vacancy_channel_keyboard,
    build_vacancy_dm_keyboard,
    build_vacancy_dm_text,
)
from src.vacancies.models import NormalizedVacancy, strip_leading_emojis
from src.vacancies.quality import build_clean_summary
from src.vacancies.router import (
    VacAdminPanelCB,
    VacSettingsCB,
    _ADMIN_PENDING_INPUT,
    handle_admin_panel,
    handle_admin_panel_callback,
    handle_admin_pending_input,
    handle_vac_settings_callback,
)
from src.vacancies.sources.habr_career import fetch_habr_remote_vacancies
from src.vacancies.sources.tg_jobs import _extract_tg_title
from src.vacancies.storage import InMemoryVacancyStorage, VacUserFilter, set_vacancy_storage
from src.vacancies import worker as vac_worker


def _make_user(uid: int, username: str | None = None, full_name: str = "User"):
    return SimpleNamespace(
        id=uid,
        username=username,
        full_name=full_name,
        first_name=full_name.split()[0],
        last_name=None,
    )


def _make_message(user, text: str = "", bot=None):
    return SimpleNamespace(
        from_user=user,
        text=text,
        bot=bot or SimpleNamespace(send_message=AsyncMock()),
        answer=AsyncMock(),
        edit_text=AsyncMock(),
    )


def _make_callback(user, bot=None):
    return SimpleNamespace(
        from_user=user,
        bot=bot or SimpleNamespace(send_message=AsyncMock()),
        message=SimpleNamespace(
            text="panel",
            html_text="panel",
            edit_text=AsyncMock(),
            edit_reply_markup=AsyncMock(),
            answer=AsyncMock(),
        ),
        answer=AsyncMock(),
    )


# 1. ui_icons.py: <tg-emoji> & icon_custom_emoji_id when enabled, clean fallback when disabled, graceful API fallback
def test_ui_icons_enabled_disabled_and_bad_request_fallback(monkeypatch):
    required_roles = (
        "bell", "briefcase", "money", "company", "globe", "grad",
        "fire", "shield", "link", "back", "flag", "mute",
        "settings", "search", "users", "ban", "play", "pause", "check", "cross",
    )
    for role in required_roles:
        assert role in ICONS
        emoji_id, fallback = ICONS[role]
        assert emoji_id.isdigit()
        assert fallback

    monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", True)
    bell_tag = ico("bell")
    assert bell_tag.startswith('<tg-emoji emoji-id="')
    assert bell_tag.endswith("</tg-emoji>")

    b_custom = btn("Открыть вакансию", "briefcase", callback_data="x")
    assert b_custom.text == "Открыть вакансию"
    assert b_custom.icon_custom_emoji_id == ICONS["briefcase"][0]

    monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", False)
    bell_plain = ico("bell")
    assert "<tg-emoji" not in bell_plain
    assert bell_plain == ICONS["bell"][1]

    b_fallback = btn("Открыть вакансию", "briefcase", callback_data="x")
    assert b_fallback.icon_custom_emoji_id is None
    assert b_fallback.text == f"{ICONS['briefcase'][1]} Открыть вакансию"

    # Test graceful TelegramBadRequest fallback in safe_send_message
    monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", True)
    err = TelegramBadRequest(
        method=SendMessage(chat_id=1, text="x"),
        message="Bad Request: DOCUMENT_INVALID (CUSTOM_EMOJI not allowed)",
    )
    bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=[err, SimpleNamespace(message_id=99)]))
    kb = build_vacancy_dm_keyboard(1, 2, "https://example.com", expanded=False)

    async def _run():
        res = await safe_send_message(
            bot_mock,
            chat_id=1,
            text=f"{ico('bell')} <b>Новая вакансия</b>",
            reply_markup=kb,
        )
        assert res.message_id == 99

    asyncio.run(_run())
    assert bot_mock.send_message.await_count == 2
    second_call = bot_mock.send_message.await_args_list[1].kwargs
    assert "<tg-emoji" not in second_call["text"]
    assert ICONS["bell"][1] in second_call["text"]
    fallback_btn = second_call["reply_markup"].inline_keyboard[0][0]
    assert fallback_btn.icon_custom_emoji_id is None
    assert "Открыть вакансию" in fallback_btn.text
    assert strip_custom_emoji_html(bell_tag) == ICONS["bell"][1]
    assert strip_custom_emoji_markup(kb).inline_keyboard[0][0].icon_custom_emoji_id is None


# 2. Default VacUserFilter profile + 1-click reset in /jobs
def test_default_user_filter_profile_and_reset_callback(monkeypatch):
    uf = VacUserFilter(user_id=42)
    assert uf.categories == ["support_chat", "moderator", "assistant"]
    assert uf.strict_remote_only is True
    assert uf.no_calls is True
    assert uf.no_sales is True
    assert uf.no_experience_only is True
    assert uf.min_quality_score == 35

    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
        try:
            await storage.upsert_user(42, username="alice", access_status="approved")
            await storage.update_user_filter(
                42,
                categories=["it"],
                no_experience_only=False,
                min_quality_score=0,
                no_calls=False,
                min_salary_rub=120_000,
            )
            cb = _make_callback(_make_user(42, username="alice"))
            await handle_vac_settings_callback(cb, VacSettingsCB(action="reset_defaults"))
            reset_f = await storage.get_user_filter(42)
            assert reset_f.categories == ["support_chat", "moderator", "assistant"]
            assert reset_f.strict_remote_only is True
            assert reset_f.no_calls is True
            assert reset_f.no_sales is True
            assert reset_f.no_experience_only is True
            assert reset_f.min_quality_score == 35
            assert reset_f.min_salary_rub == 0
        finally:
            set_vacancy_storage(None)

    asyncio.run(_run())


# 3. All 6 production dump fixes
def test_six_parsing_and_layout_fixes():
    # Fix 1: Habr skills without broken commas/fragments
    raw_habr_desc = (
        "От 40 000 ₽ до 55 000 ₽. "
        "Обязанности: поддержка веб-сервисов и автоматизация. "
        "Требуемые навыки: #React.js, #1C:ERP, #CI/CD, #Яндекс.Метрика."
    )
    summary = build_clean_summary("Специалист", raw_habr_desc, "HabrCo")
    assert "React.js" in summary
    assert "1C:ERP" in summary
    assert "CI/CD" in summary
    assert "Яндекс.Метрика" in summary
    assert ", , ," not in summary
    # Fix 2 (summary part): leading duplicated salary stripped
    assert "От 40 000" not in summary

    # Fix 2 (Habr RSS title + salary extraction preserved)
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Требуется «Оператор чат-поддержки» (от 40 000 до 55 000 ₽)</title>
          <link>https://career.habr.com/vacancies/200001</link>
          <description>От 40 000 ₽ до 55 000 ₽. Работа в чате. Требуемые навыки: #React.js, #1C:ERP, #CI/CD.</description>
        </item>
        <item>
          <title>Требуется «Аналитик» (Москва, от 70 000 до 104 000 ₽)</title>
          <link>https://career.habr.com/vacancies/200002</link>
          <description>От 70 000 ₽ до 104 000 ₽. Аналитика данных.</description>
        </item>
      </channel>
    </rss>
    """

    async def _fetch():
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=rss_xml))
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_habr_remote_vacancies(client, limit=10)

    items = asyncio.run(_fetch())
    assert len(items) == 2
    assert items[0].title == "Оператор чат-поддержки"
    assert (items[0].salary_from, items[0].salary_to) == (40_000, 55_000)
    assert "Навыки: React.js, 1C:ERP, CI/CD" in items[0].description_clean
    assert items[1].title == "Аналитик (Москва)"
    assert (items[1].salary_from, items[1].salary_to) == (70_000, 104_000)

    # Fix 3: @dnative_job generic headers skipped
    assert _extract_tg_title("Вакансия — Удалённо\nКонтент-менеджер в онлайн-школу\nОбязанности...") == "Контент-менеджер в онлайн-школу"
    assert _extract_tg_title("Вакансия — Санкт-Петербург / Удалённо\nСпециалист поддержки\nГрафик 5/2") == "Специалист поддержки"
    assert _extract_tg_title("Вакансия — Москва\nАссистент руководителя\nОклад 60 000 ₽") == "Ассистент руководителя"

    # Fix 4: leading double emojis stripped in both tg_jobs and dispatcher
    assert strip_leading_emojis("💻 ⏺️Контент-лид") == "Контент-лид"
    assert strip_leading_emojis("📋 🏒 Ассистент") == "Ассистент"
    assert _extract_tg_title("💻 ⏺️Контент-лид\nУдалённо, оклад 80 000 ₽") == "Контент-лид"
    vac_emoji = NormalizedVacancy(
        source="tg",
        external_id="e1",
        content_hash="h_e1",
        title="📋 🏒 Ассистент руководителя",
        url="https://t.me/ch/1",
        work_format_ids=["REMOTE"],
        bait_verdict="clean",
    )
    dm = build_vacancy_dm_text(vac_emoji, expanded=False)
    assert "<b>Ассистент руководителя</b>" in dm
    assert "🏒" not in dm

    # Fix 5: compact mobile button "Скрыть компанию" on its own row
    kb_exp = build_vacancy_dm_keyboard(1, 2, "https://example.com", expanded=True, can_mute_employer=True)
    assert [b.text for b in kb_exp.inline_keyboard[-1]] == ["⊘ Скрыть компанию"]

    # Fix 6: field work leak ("выезжать на производство")
    vac_field = NormalizedVacancy(
        source="hh",
        external_id="f1",
        content_hash="h_f1",
        title="Ассистент продюсера",
        description_clean="Частично удалённо, но нужно два раза в неделю выезжать на производство и съёмки.",
        work_format_ids=["REMOTE"],
    )
    analysis = analyze_vacancy_heuristics(vac_field)
    assert analysis.is_courier_or_field is True
    assert "courier_or_field" in analysis.bait_reasons


# 4. Whitelist by @username + optional VACANCY_CHANNEL_ID broadcast
def test_preapproved_username_whitelist_and_channel_showcase(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()

        added = await storage.add_preapproved_username(" @TestUser ", added_by=1001)
        assert added == "testuser"
        assert await storage.is_preapproved_username("TestUser") is True
        assert await storage.list_preapproved_usernames() == ["testuser"]

        decision = await evaluate_user_access(
            storage=storage,
            telegram_id=5555,
            username="TestUser",
            full_name="Test User",
            admin_user_id=1001,
        )
        assert decision.access_status == "approved"
        assert decision.should_notify_admin is False
        assert decision.user_filter is not None
        assert decision.user_filter.no_experience_only is True
        assert decision.user_filter.min_quality_score == 35
        # Consumed after approval
        assert await storage.is_preapproved_username("testuser") is False

        # Showcase channel broadcast when VACANCY_CHANNEL_ID is set
        monkeypatch.setattr(settings, "VACANCY_CHANNEL_ID", "@vac_showcase")
        bot_mock = SimpleNamespace(send_message=AsyncMock())

        top_vac = NormalizedVacancy(
            source="habr",
            external_id="top_1",
            content_hash="ch_top_1",
            title="Оператор чат-поддержки",
            employer_name="GoodCloud",
            salary_from=60_000,
            salary_to=75_000,
            currency="RUR",
            url="https://career.habr.com/vacancies/top_1",
            description_clean=(
                "Рассмотрим без опыта, оплачиваемое обучение с нуля, оформление по ТК РФ, "
                "график 5/2, работа только в чате без звонков и без продаж."
            ),
            work_format_ids=["REMOTE"],
            categories=["support_chat"],
        )

        async def _fake_habr(*args, **kwargs):
            return [top_vac]

        async def _fake_tg(*args, **kwargs):
            return []

        async def _fake_antifraud(*args, **kwargs):
            vac = kwargs["vacancy"]
            vac.bait_verdict = "clean"
            vac.quality_score = 72
            vac.llm_checked = True
            return SimpleNamespace(bait_verdict="clean", llm_checked=True)

        monkeypatch.setattr(vac_worker, "fetch_habr_remote_vacancies", _fake_habr)
        monkeypatch.setattr(vac_worker, "fetch_tg_job_channels", _fake_tg)
        monkeypatch.setattr(vac_worker, "fetch_kadrof_remote_vacancies", _fake_tg)
        monkeypatch.setattr(vac_worker, "fetch_budu_remote_vacancies", _fake_tg)
        monkeypatch.setattr(vac_worker, "evaluate_vacancy_antifraud", _fake_antifraud)

        res = await vac_worker.run_vacancy_ingest_cycle(
            storage=storage,
            bot=bot_mock,
            hh_access_token="",
            tg_channels=(),
        )
        assert res["channel_posted"] == 1
        assert bot_mock.send_message.await_count == 1
        call_kwargs = bot_mock.send_message.await_args.kwargs
        assert call_kwargs["chat_id"] == "@vac_showcase"
        chan_kb = call_kwargs["reply_markup"]
        assert len(chan_kb.inline_keyboard) == 1
        assert chan_kb.inline_keyboard[0][0].url == "https://career.habr.com/vacancies/top_1"
        assert chan_kb.inline_keyboard[0][0].callback_data is None
        assert build_vacancy_channel_keyboard("") is None

    asyncio.run(_run())


# 5. Interactive /admin panel: ACL, main menu, submenus via edit_text, pending input flows
def test_admin_panel_acl_and_navigation(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        _ADMIN_PENDING_INPUT.clear()
        monkeypatch.setattr(settings, "ADMIN_USER_ID", 1001)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)

        try:
            # Non-admin blocked on /admin and callback
            non_admin = _make_user(2002, username="guest")
            msg_guest = _make_message(non_admin)
            await handle_admin_panel(msg_guest)
            assert msg_guest.answer.await_count == 0

            cb_guest = _make_callback(non_admin)
            await handle_admin_panel_callback(cb_guest, VacAdminPanelCB(action="main"))
            assert cb_guest.answer.await_args.kwargs.get("show_alert") is True
            assert cb_guest.message.edit_text.await_count == 0

            # Admin opens /admin main screen
            admin = _make_user(1001, username="boss")
            msg_admin = _make_message(admin)
            await handle_admin_panel(msg_admin)
            assert msg_admin.answer.await_count == 1
            main_text = msg_admin.answer.await_args.args[0]
            main_kb = msg_admin.answer.await_args.kwargs["reply_markup"]
            assert "<blockquote>" in main_text
            assert "Groq LLM" in main_text
            assert [len(row) for row in main_kb.inline_keyboard] == [2, 2, 2, 2]

            # Status submenu via edit_text
            cb_admin = _make_callback(admin)
            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="status"))
            assert cb_admin.message.edit_text.await_count == 1
            status_text = cb_admin.message.edit_text.await_args.args[0]
            assert "Телеметрия модуля вакансий" in status_text
            assert "Groq сегодня" in status_text

            # Access submenu -> ask_whitelist -> send @NewFriend -> saved in whitelist
            cb_admin.message.edit_text.reset_mock()
            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="access"))
            assert "Управление доступами" in cb_admin.message.edit_text.await_args.args[0]

            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="ask_whitelist"))
            assert 1001 in _ADMIN_PENDING_INPUT
            msg_input = _make_message(admin, text="@NewFriend")
            await handle_admin_pending_input(msg_input)
            assert await storage.is_preapproved_username("newfriend") is True
            assert "@newfriend" in msg_input.answer.await_args.args[0]

            # Blocklist submenu -> ask_ban_word -> send stopword -> saved in blocklist
            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="blocklist"))
            assert "Глобальный блок-лист" in cb_admin.message.edit_text.await_args.args[0]

            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="ask_ban_word"))
            msg_ban = _make_message(admin, text="криптопирамида")
            await handle_admin_pending_input(msg_ban)
            rules = await storage.list_blocklist_rules("text_regex")
            assert any("криптопирамида" in r.pattern for r in rules)

            # Purge via /admin callback
            cb_admin.message.edit_text.reset_mock()
            await handle_admin_panel_callback(cb_admin, VacAdminPanelCB(action="purge"))
            assert "Очищено старых вакансий" in cb_admin.message.edit_text.await_args.args[0]
        finally:
            _ADMIN_PENDING_INPUT.clear()
            set_vacancy_storage(None)

    asyncio.run(_run())
