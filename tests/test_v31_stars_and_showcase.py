from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.bot import (
    get_expected_price,
    process_pre_checkout,
    process_successful_payment,
)
from src.config import settings
from src.vacancies import worker as vac_worker
from src.vacancies.dispatcher import (
    build_vacancy_channel_keyboard,
    build_vacancy_channel_text,
    dispatch_pending_deliveries,
)
from src.vacancies.models import NormalizedVacancy
from src.vacancies.router import (
    VacSettingsCB,
    _build_subscription_menu,
    _build_vac_status_text,
    handle_vac_settings_callback,
)
from src.vacancies.storage import (
    InMemoryVacancyStorage,
    set_vacancy_storage,
)


def _make_clean_vacancy(ext_id: str, quality_score: int = 72, llm_checked: bool = True) -> NormalizedVacancy:
    return NormalizedVacancy(
        source="habr",
        external_id=ext_id,
        content_hash=f"ch_{ext_id}",
        title=f"Оператор чат-поддержки #{ext_id}",
        employer_name="CloudDesk",
        salary_from=60_000,
        salary_to=75_000,
        currency="RUR",
        url=f"https://career.habr.com/vacancies/{ext_id}",
        description_clean="Работа только в чате без звонков и продаж, обучение с нуля.",
        work_format_ids=["REMOTE"],
        categories=["support_chat"],
        bait_verdict="clean",
        quality_score=quality_score,
        llm_checked=llm_checked,
    )


def test_activate_extend_and_expire_vacancy_pro_plan():
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        await storage.upsert_user(telegram_id=7001, username="alice", access_status="approved")

        # 1. Initial activation
        u1 = await storage.activate_vacancy_pro_plan(
            telegram_id=7001,
            days=30,
            payment_payload="vac_pro:7001:1700000001",
            amount_xtr=100,
        )
        assert u1 is not None
        assert u1.plan == "pro"
        assert u1.plan_expires_at is not None
        first_exp = u1.plan_expires_at
        assert await storage.count_active_pro_users() == 1
        assert len(storage._fl_payments) == 1
        assert storage._fl_payments[0]["payload"] == "vac_pro:7001:1700000001"
        assert storage._fl_payments[0]["amount"] == 100
        assert storage._fl_payments[0]["currency"] == "XTR"

        # 2. Extension stacks on top of existing plan_expires_at
        u2 = await storage.activate_vacancy_pro_plan(
            telegram_id=7001,
            days=30,
            payment_payload="vac_pro:7001:1700000002",
            amount_xtr=100,
        )
        assert u2 is not None
        assert u2.plan == "pro"
        assert u2.plan_expires_at is not None
        assert (u2.plan_expires_at - first_exp) >= timedelta(days=29, hours=23)
        assert len(storage._fl_payments) == 2

        # 3. Expiration reverts plan -> free
        future_now = u2.plan_expires_at + timedelta(seconds=10)
        assert await storage.count_active_pro_users(now_utc=future_now) == 0
        expired = await storage.expire_overdue_pro_plans(now_utc=future_now)
        assert expired == 1
        reloaded = await storage.get_user(7001)
        assert reloaded is not None
        assert reloaded.plan == "free"

    asyncio.run(_run())


def test_free_daily_limit_and_unlimited_exemptions(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        monkeypatch.setattr(settings, "ADMIN_USER_ID", 9001)
        monkeypatch.setattr(settings, "VACANCY_FREE_DAILY_LIMIT", 2)

        # Free user (quiet hours off)
        await storage.upsert_user(telegram_id=101, username="free_u", access_status="approved")
        await storage.update_user_settings(101, quiet_start_hour=None, quiet_end_hour=None)

        # Pro user
        await storage.upsert_user(telegram_id=102, username="pro_u", access_status="approved")
        await storage.update_user_settings(102, quiet_start_hour=None, quiet_end_hour=None)
        await storage.activate_vacancy_pro_plan(102, days=30, payment_payload="vac_pro:102:1", amount_xtr=100)

        # Admin user (plan=free, but ADMIN_USER_ID is unlimited)
        await storage.upsert_user(telegram_id=9001, username="boss", role="admin", access_status="approved")
        await storage.update_user_settings(9001, quiet_start_hour=None, quiet_end_hour=None)

        # Whitelist user (preapproved username)
        await storage.upsert_user(telegram_id=103, username="vip_friend", access_status="approved")
        await storage.update_user_settings(103, quiet_start_hour=None, quiet_end_hour=None)
        await storage.add_preapproved_username("vip_friend", added_by=9001)

        vacs = [_make_clean_vacancy(f"v{i}") for i in range(4)]
        saved = await storage.save_vacancies_returning(vacs)
        pairs = [(uid, vid) for vid, _ in saved for uid in (101, 102, 9001, 103)]
        await storage.enqueue_deliveries(pairs)

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        now = datetime.now(timezone.utc)
        stats = await dispatch_pending_deliveries(
            bot_mock,
            storage,
            limit=50,
            now_utc=now,
            global_delay_sec=0.0,
            per_user_delay_sec=0.0,
        )

        # Free user gets 2, 2 deferred; Pro (4), Admin (4), Whitelist (4) get all 4
        assert stats["sent"] == 2 + 4 + 4 + 4
        assert stats["limit_deferred"] == 2
        assert await storage.count_user_sent_deliveries_today(101, now_utc=now) == 2
        assert await storage.count_user_sent_deliveries_today(102, now_utc=now) == 4
        assert await storage.count_user_sent_deliveries_today(9001, now_utc=now) == 4
        assert await storage.count_user_sent_deliveries_today(103, now_utc=now) == 4

    asyncio.run(_run())


def test_stars_invoice_precheckout_and_successful_payment_for_vac_pro(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        set_vacancy_storage(storage)
        monkeypatch.setattr(settings, "VACANCY_MODULE_ENABLED", True)
        monkeypatch.setattr(settings, "VACANCY_PRO_PRICE_XTR", 100)
        monkeypatch.setattr(settings, "VACANCY_PRO_DAYS", 30)
        monkeypatch.setattr(settings, "ADMIN_LOG_CHAT_ID", None)
        monkeypatch.setattr(settings, "ADMIN_USER_ID", None)
        monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", True)

        user = await storage.upsert_user(telegram_id=5050, username="buyer", access_status="approved")
        await storage.ensure_default_filter(5050)

        # 1. Subscription menu renders strictly in Unicode without <tg-emoji>
        sub_text, sub_kb = _build_subscription_menu(user, set())
        assert "<tg-emoji" not in sub_text
        assert "Free:" in sub_text
        assert "100 Stars" in sub_text
        assert sub_kb.inline_keyboard[0][0].icon_custom_emoji_id is None

        # 2. Clicking buy_pro sends XTR invoice with empty provider_token and vac_pro:<uid>:<ts>
        msg_mock = SimpleNamespace(
            answer_invoice=AsyncMock(),
            edit_text=AsyncMock(),
        )
        cb_mock = SimpleNamespace(
            from_user=SimpleNamespace(id=5050, username="buyer"),
            message=msg_mock,
            answer=AsyncMock(),
        )
        await handle_vac_settings_callback(cb_mock, VacSettingsCB(action="buy_pro"))
        assert msg_mock.answer_invoice.await_count == 1
        inv_kwargs = msg_mock.answer_invoice.await_args.kwargs
        assert inv_kwargs["currency"] == "XTR"
        assert inv_kwargs["provider_token"] == ""
        payload = inv_kwargs["payload"]
        assert payload.startswith("vac_pro:5050:")
        assert get_expected_price(payload) == 100
        assert get_expected_price("vac_pro:invalid") is None

        # 3. PreCheckoutQuery succeeds
        pcq = SimpleNamespace(
            invoice_payload=payload,
            currency="XTR",
            total_amount=100,
            from_user=SimpleNamespace(id=5050),
            answer=AsyncMock(),
        )
        await process_pre_checkout(pcq)
        pcq.answer.assert_awaited_once_with(ok=True)

        # 4. Successful payment activates Pro, writes fl_payments once, skips VIP invite link
        sqlite_mock = AsyncMock()
        monkeypatch.setattr("src.bot.record_payment", sqlite_mock)
        pay_msg = SimpleNamespace(
            from_user=SimpleNamespace(id=5050, language_code="ru"),
            successful_payment=SimpleNamespace(
                telegram_payment_charge_id="chg_vac_1",
                invoice_payload=payload,
                total_amount=100,
                currency="XTR",
            ),
            answer=AsyncMock(),
        )
        await process_successful_payment(pay_msg)
        updated = await storage.get_user(5050)
        assert updated is not None
        assert updated.plan == "pro"
        assert updated.plan_expires_at is not None
        assert len(storage._fl_payments) == 1
        assert storage._fl_payments[0]["payload"] == payload
        assert sqlite_mock.await_count == 1
        assert sqlite_mock.await_args.kwargs.get("record_postgres") is False
        assert pay_msg.answer.await_count == 1
        dm_confirm = pay_msg.answer.await_args.args[0]
        assert "Pro" in dm_confirm
        assert "<tg-emoji" not in dm_confirm

        # 5. /admin Status reflects active Pro count
        status_text = await _build_vac_status_text(storage)
        assert "Подписки Pro (активных): <b>1</b>" in status_text

    asyncio.run(_run())


def test_showcase_channel_requires_llm_checked_and_unicode_only(monkeypatch):
    async def _run():
        storage = InMemoryVacancyStorage()
        await storage.init()
        monkeypatch.setattr(settings, "VACANCY_CHANNEL_ID", "@vac_showcase")
        monkeypatch.setattr(settings, "BOT_USERNAME", "LeadRadarBot")
        monkeypatch.setattr(settings, "CUSTOM_EMOJI_ENABLED", True)

        vac_verified = _make_clean_vacancy("top_llm", quality_score=75, llm_checked=True)
        vac_unverified = _make_clean_vacancy("top_nollm", quality_score=80, llm_checked=False)
        vac_low = _make_clean_vacancy("low_llm", quality_score=60, llm_checked=True)

        async def _fake_habr(*args, **kwargs):
            return [vac_verified, vac_unverified, vac_low]

        async def _fake_empty(*args, **kwargs):
            return []

        async def _fake_antifraud(*args, **kwargs):
            vac = kwargs["vacancy"]
            return SimpleNamespace(bait_verdict=vac.bait_verdict, llm_checked=vac.llm_checked)

        monkeypatch.setattr(vac_worker, "fetch_habr_remote_vacancies", _fake_habr)
        monkeypatch.setattr(vac_worker, "fetch_tg_job_channels", _fake_empty)
        monkeypatch.setattr(vac_worker, "fetch_kadrof_remote_vacancies", _fake_empty)
        monkeypatch.setattr(vac_worker, "fetch_budu_remote_vacancies", _fake_empty)
        monkeypatch.setattr(vac_worker, "evaluate_vacancy_antifraud", _fake_antifraud)

        bot_mock = SimpleNamespace(send_message=AsyncMock())
        res = await vac_worker.run_vacancy_ingest_cycle(
            storage=storage,
            bot=bot_mock,
            hh_access_token="",
            tg_channels=(),
        )
        # Only vac_verified (clean + llm_checked=True + quality_score >= 65) is posted
        assert res["channel_posted"] == 1
        assert bot_mock.send_message.await_count == 1
        call_kwargs = bot_mock.send_message.await_args.kwargs
        sent_text = call_kwargs["text"]
        sent_kb = call_kwargs["reply_markup"]

        assert "<tg-emoji" not in sent_text
        assert "https://t.me/LeadRadarBot?start=jobs" in sent_text
        assert "@LeadRadarBot" in sent_text
        assert len(sent_kb.inline_keyboard) == 1
        assert sent_kb.inline_keyboard[0][0].icon_custom_emoji_id is None
        assert sent_kb.inline_keyboard[0][0].url == vac_verified.url

        # Direct helper check
        helper_text = build_vacancy_channel_text(vac_verified, bot_username="LeadRadarBot")
        assert "<tg-emoji" not in helper_text
        assert build_vacancy_channel_keyboard("") is None

    asyncio.run(_run())
