from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional, Sequence

import httpx
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError

from src.config import settings
from src.ui_icons import safe_send_message
from src.vacancies.antifraud import TARGET_LLM_CATEGORIES, evaluate_vacancy_antifraud
from src.vacancies.dispatcher import (
    build_daily_digest_text,
    build_vacancy_channel_keyboard,
    build_vacancy_channel_text,
    dispatch_pending_deliveries,
)
from src.vacancies.matcher import match_vacancies_fanout, match_vacancy_for_user
from src.vacancies.models import NormalizedVacancy
from src.vacancies.sources import (
    fetch_budu_remote_vacancies,
    fetch_habr_remote_vacancies,
    fetch_hh_remote_vacancies,
    fetch_kadrof_remote_vacancies,
    fetch_tg_job_channels,
)
from src.vacancies.storage import VacancyStorage, get_vacancy_storage

logger = logging.getLogger(__name__)

VACANCY_STATS: Dict[str, Any] = {
    "last_ingest_at": None,
    "last_dispatch_at": None,
    "cycles_total": 0,
    "hh_raw": 0,
    "hh_status": "ok",
    "tg_raw": 0,
    "habr_raw": 0,
    "kadrof_raw": 0,
    "budu_raw": 0,
    "saved_new": 0,
    "clean": 0,
    "suspect": 0,
    "rejected": 0,
    "llm_checked": 0,
    "enqueued": 0,
    "dm_sent_total": 0,
    "dm_failed_total": 0,
    "dm_blocked_total": 0,
    "dm_quiet_deferred": 0,
    "last_errors": [],
}


def _record_error(err: str) -> None:
    errors: List[str] = VACANCY_STATS.setdefault("last_errors", [])
    errors.append(str(err)[:200])
    if len(errors) > 5:
        del errors[:-5]


def parse_tg_channels_csv(raw: str) -> List[str]:
    return [
        c.strip().lstrip("@")
        for c in (raw or "").split(",")
        if c.strip().lstrip("@")
    ]


async def run_vacancy_ingest_cycle(
    storage: VacancyStorage,
    *,
    bot: Optional[Bot] = None,
    client: Optional[httpx.AsyncClient] = None,
    hh_user_agent: str = "",
    hh_access_token: Optional[str] = None,
    tg_channels: Sequence[str] = (),
    llm_api_key: str = "",
    llm_base_url: str = "",
    llm_model: str = "",
    per_page: int = 40,
    max_details: int = 20,
    detail_delay_sec: float = 0.35,
) -> Dict[str, Any]:
    """Fetch new vacancies from HH, Habr & TG in parallel, run antifraud+quality, save all, and enqueue clean matches."""
    user_agent = hh_user_agent or settings.HH_USER_AGENT
    all_blocklist_rules = await storage.list_blocklist_rules()
    blocked_employer_ids = {
        r.pattern for r in all_blocklist_rules if r.rule_type == "employer_id" and r.pattern
    }
    blocked_tg_channels = {
        r.pattern.strip().lstrip("@").lower()
        for r in all_blocklist_rules
        if r.rule_type == "tg_channel" and r.pattern
    }

    known_hh_ids, known_tg_ids, known_habr_ids, known_kadrof_ids, known_budu_ids = await asyncio.gather(
        storage.list_recent_external_ids("hh", limit=500),
        storage.list_recent_external_ids("tg", limit=500),
        storage.list_recent_external_ids("habr", limit=500),
        storage.list_recent_external_ids("kadrof", limit=500),
        storage.list_recent_external_ids("budu", limit=500),
    )

    hh_stats: Dict[str, Any] = {}
    tg_stats: Dict[str, Any] = {}
    habr_stats: Dict[str, Any] = {}
    kadrof_stats: Dict[str, Any] = {}
    budu_stats: Dict[str, Any] = {}
    cycle_errors: List[str] = []
    fetched: List[NormalizedVacancy] = []

    skip_hh = (
        (hh_access_token is not None and not hh_access_token.strip())
        or (hh_access_token is None and client is None)
    )
    hh_status = "skipped (no token)" if skip_hh else "ok"

    active_tg_channels = [
        c.strip().lstrip("@")
        for c in tg_channels
        if c.strip().lstrip("@") and c.strip().lstrip("@").lower() not in blocked_tg_channels
    ]

    owns_client = client is None
    http_client = (
        client
        if client is not None
        else httpx.AsyncClient(
            timeout=15.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    )
    try:
        async def _fetch_hh() -> List[NormalizedVacancy]:
            if skip_hh:
                return []
            try:
                items = await fetch_hh_remote_vacancies(
                    client=http_client,
                    user_agent=user_agent,
                    access_token=hh_access_token or "",
                    per_page=per_page,
                    known_external_ids=known_hh_ids,
                    blocked_employer_ids=blocked_employer_ids,
                    max_details=max_details,
                    detail_delay_sec=detail_delay_sec,
                    stats_out=hh_stats,
                )
                for err in hh_stats.get("errors") or []:
                    cycle_errors.append(f"hh: {err}")
                if items:
                    extra_known = await storage.get_known_external_ids(
                        "hh", [v.external_id for v in items]
                    )
                    return [v for v in items if v.external_id not in extra_known]
                return []
            except Exception as exc:
                msg = f"hh fetch error: {exc}"
                logger.warning(f"[vacancies] {msg}")
                cycle_errors.append(msg)
                return []

        async def _fetch_habr() -> List[NormalizedVacancy]:
            try:
                items = await fetch_habr_remote_vacancies(
                    client=http_client,
                    known_external_ids=known_habr_ids,
                    stats_out=habr_stats,
                )
                for err in habr_stats.get("errors") or []:
                    cycle_errors.append(f"habr: {err}")
                if items:
                    extra_known = await storage.get_known_external_ids(
                        "habr", [v.external_id for v in items]
                    )
                    return [v for v in items if v.external_id not in extra_known]
                return []
            except Exception as exc:
                msg = f"habr fetch error: {exc}"
                logger.warning(f"[vacancies] {msg}")
                cycle_errors.append(msg)
                return []

        async def _fetch_tg() -> List[NormalizedVacancy]:
            if not active_tg_channels:
                return []
            try:
                items = await fetch_tg_job_channels(
                    client=http_client,
                    channels=active_tg_channels,
                    known_external_ids=known_tg_ids,
                    stats_out=tg_stats,
                )
                for err in tg_stats.get("errors") or []:
                    cycle_errors.append(f"tg: {err}")
                if items:
                    extra_known = await storage.get_known_external_ids(
                        "tg", [v.external_id for v in items]
                    )
                    return [v for v in items if v.external_id not in extra_known]
                return []
            except Exception as exc:
                msg = f"tg fetch error: {exc}"
                logger.warning(f"[vacancies] {msg}")
                cycle_errors.append(msg)
                return []

        async def _fetch_kadrof() -> List[NormalizedVacancy]:
            if not getattr(settings, "KADROF_ENABLED", True):
                return []
            try:
                items = await fetch_kadrof_remote_vacancies(
                    client=http_client,
                    known_external_ids=known_kadrof_ids,
                    stats_out=kadrof_stats,
                )
                for err in kadrof_stats.get("errors") or []:
                    cycle_errors.append(f"kadrof: {err}")
                if items:
                    extra_known = await storage.get_known_external_ids(
                        "kadrof", [v.external_id for v in items]
                    )
                    return [v for v in items if v.external_id not in extra_known]
                return []
            except Exception as exc:
                msg = f"kadrof fetch error: {exc}"
                logger.warning(f"[vacancies] {msg}")
                cycle_errors.append(msg)
                return []

        async def _fetch_budu() -> List[NormalizedVacancy]:
            if not getattr(settings, "BUDU_ENABLED", True):
                return []
            try:
                items = await fetch_budu_remote_vacancies(
                    client=http_client,
                    known_external_ids=known_budu_ids,
                    stats_out=budu_stats,
                )
                for err in budu_stats.get("errors") or []:
                    cycle_errors.append(f"budu: {err}")
                if items:
                    extra_known = await storage.get_known_external_ids(
                        "budu", [v.external_id for v in items]
                    )
                    return [v for v in items if v.external_id not in extra_known]
                return []
            except Exception as exc:
                msg = f"budu fetch error: {exc}"
                logger.warning(f"[vacancies] {msg}")
                cycle_errors.append(msg)
                return []

        # 1. Parallel fetch across HH, Habr Career, TG, Kadrof & Budu using one shared AsyncClient
        hh_new, habr_new, tg_new, kadrof_new, budu_new = await asyncio.gather(
            _fetch_hh(),
            _fetch_habr(),
            _fetch_tg(),
            _fetch_kadrof(),
            _fetch_budu(),
        )
        fetched.extend(hh_new)
        fetched.extend(habr_new)
        fetched.extend(tg_new)
        fetched.extend(kadrof_new)
        fetched.extend(budu_new)

        # 2. Batch-preload dedup hashes & deduplicate inside batch + against last 72h DB hashes
        existing_hashes = (
            await storage.get_existing_content_hashes(
                [v.content_hash for v in fetched if v.content_hash]
            )
            if fetched
            else set()
        )
        deduped_fetched: List[NormalizedVacancy] = []
        seen_batch_hashes: set[str] = set()
        for vac in fetched:
            ch = (vac.content_hash or "").strip()
            if ch:
                if ch in seen_batch_hashes or ch in existing_hashes:
                    continue
                seen_batch_hashes.add(ch)
            deduped_fetched.append(vac)
        fetched = deduped_fetched

        employer_counts = (
            await storage.count_recent_by_employers(
                [v.employer_id for v in fetched if v.employer_id]
            )
            if fetched
            else {}
        )

        # 3. Antifraud + quality evaluation (heuristics + optional LLM gray zone / top-no-exp)
        use_llm = bool(llm_api_key and llm_base_url and llm_model)
        clean_cnt = 0
        suspect_cnt = 0
        rejected_cnt = 0
        llm_cnt = 0

        for vac in fetched:
            emp_cnt = employer_counts.get(vac.employer_id, 0) if vac.employer_id else 0
            dup_hash = bool(vac.content_hash and vac.content_hash in existing_hashes)
            vac_has_target_cat = bool(set(vac.categories or ()) & TARGET_LLM_CATEGORIES)
            analysis = await evaluate_vacancy_antifraud(
                vacancy=vac,
                storage=storage,
                client=http_client if (use_llm and vac_has_target_cat) else None,
                llm_api_key=llm_api_key,
                llm_base_url=llm_base_url,
                llm_model=llm_model,
                use_llm=use_llm and vac_has_target_cat,
                blocklist_rules=all_blocklist_rules,
                recent_employer_count=emp_cnt,
                is_duplicate_hash=dup_hash,
            )
            if vac.content_hash:
                existing_hashes.add(vac.content_hash)
            if vac.employer_id:
                employer_counts[vac.employer_id] = emp_cnt + 1
            if analysis.bait_verdict == "clean":
                clean_cnt += 1
            elif analysis.bait_verdict == "suspect":
                suspect_cnt += 1
            else:
                rejected_cnt += 1
            if analysis.llm_checked:
                llm_cnt += 1
    finally:
        if owns_client:
            await http_client.aclose()

    # 4. Save ALL analyzed vacancies (clean, suspect, rejected) so they aren't re-checked
    saved_pairs = await storage.save_vacancies_returning(fetched)
    saved_new = len(saved_pairs)

    # 5. Match clean newly saved vacancies against active approved subscribers
    enqueued = 0
    if saved_pairs:
        subscribers = await storage.list_active_approved_users_with_filters()
        if subscribers:
            delivery_pairs = match_vacancies_fanout(saved_pairs, subscribers)
            if delivery_pairs:
                enqueued = await storage.enqueue_deliveries(delivery_pairs)

    # 5.1. Optional showcase channel broadcast for top clean LLM-verified vacancies (quality_score >= 65)
    channel_posted = 0
    channel_id = (settings.VACANCY_CHANNEL_ID or "").strip()
    if bot is not None and channel_id and saved_pairs:
        for _, vac in saved_pairs:
            if vac.bait_verdict != "clean" or not vac.llm_checked or vac.quality_score < 65:
                continue
            try:
                await safe_send_message(
                    bot,
                    chat_id=channel_id,
                    text=build_vacancy_channel_text(vac, bot_username=settings.BOT_USERNAME),
                    reply_markup=build_vacancy_channel_keyboard(vac.url),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                channel_posted += 1
            except Exception as exc:
                msg = f"channel post error ({channel_id}): {exc}"
                logger.warning(f"[vacancies] {msg}")
                cycle_errors.append(msg)

    # 6. Update global telemetry
    now_utc = datetime.now(timezone.utc)
    hh_raw = int(hh_stats.get("raw_count", 0))
    tg_raw = int(tg_stats.get("raw_count", 0))
    habr_raw = int(habr_stats.get("raw_count", 0))
    kadrof_raw = int(kadrof_stats.get("raw_count", 0))
    budu_raw = int(budu_stats.get("raw_count", 0))

    VACANCY_STATS["last_ingest_at"] = now_utc
    VACANCY_STATS["cycles_total"] = int(VACANCY_STATS.get("cycles_total", 0)) + 1
    VACANCY_STATS["hh_raw"] = int(VACANCY_STATS.get("hh_raw", 0)) + hh_raw
    VACANCY_STATS["hh_status"] = hh_status
    VACANCY_STATS["tg_raw"] = int(VACANCY_STATS.get("tg_raw", 0)) + tg_raw
    VACANCY_STATS["habr_raw"] = int(VACANCY_STATS.get("habr_raw", 0)) + habr_raw
    VACANCY_STATS["kadrof_raw"] = int(VACANCY_STATS.get("kadrof_raw", 0)) + kadrof_raw
    VACANCY_STATS["budu_raw"] = int(VACANCY_STATS.get("budu_raw", 0)) + budu_raw
    VACANCY_STATS["saved_new"] = int(VACANCY_STATS.get("saved_new", 0)) + saved_new
    VACANCY_STATS["clean"] = int(VACANCY_STATS.get("clean", 0)) + clean_cnt
    VACANCY_STATS["suspect"] = int(VACANCY_STATS.get("suspect", 0)) + suspect_cnt
    VACANCY_STATS["rejected"] = int(VACANCY_STATS.get("rejected", 0)) + rejected_cnt
    VACANCY_STATS["llm_checked"] = int(VACANCY_STATS.get("llm_checked", 0)) + llm_cnt
    VACANCY_STATS["enqueued"] = int(VACANCY_STATS.get("enqueued", 0)) + enqueued
    for err in cycle_errors:
        _record_error(err)

    return {
        "hh_raw": hh_raw,
        "hh_status": hh_status,
        "tg_raw": tg_raw,
        "habr_raw": habr_raw,
        "kadrof_raw": kadrof_raw,
        "budu_raw": budu_raw,
        "fetched": len(fetched),
        "saved_new": saved_new,
        "clean": clean_cnt,
        "suspect": suspect_cnt,
        "rejected": rejected_cnt,
        "llm_checked": llm_cnt,
        "enqueued": enqueued,
        "channel_posted": channel_posted,
        "errors": cycle_errors,
    }


async def vacancy_ingest_loop(bot: Bot) -> None:
    """Background loop polling HH & TG channels periodically and cleaning old vacancies daily."""
    base_interval = max(60, int(settings.VACANCY_POLL_INTERVAL_SECONDS))
    consecutive_errors = 0
    last_cleanup_at: Optional[datetime] = None
    logger.info(f"[vacancies] Ingest background loop started (interval={base_interval}s).")

    async with httpx.AsyncClient(
        timeout=15.0,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    ) as shared_client:
        while True:
            sleep_for = base_interval
            try:
                storage = get_vacancy_storage()
                if storage is not None and settings.VACANCY_MODULE_ENABLED:
                    tg_channels = parse_tg_channels_csv(settings.VACANCY_TG_CHANNELS)
                    summary = await run_vacancy_ingest_cycle(
                        storage=storage,
                        bot=bot,
                        client=shared_client,
                        hh_user_agent=settings.HH_USER_AGENT,
                        hh_access_token=settings.HH_ACCESS_TOKEN,
                        tg_channels=tg_channels,
                        llm_api_key=settings.LLM_API_KEY,
                        llm_base_url=settings.LLM_BASE_URL,
                        llm_model=settings.LLM_MODEL,
                    )
                    logger.info(
                        "[vacancies] Ingest cycle done: "
                        f"hh={summary['hh_status']} habr_raw={summary['habr_raw']} tg_raw={summary['tg_raw']} "
                        f"kadrof_raw={summary['kadrof_raw']} budu_raw={summary['budu_raw']} "
                        f"new={summary['saved_new']} clean={summary['clean']} "
                        f"suspect={summary['suspect']} rejected={summary['rejected']} "
                        f"llm={summary['llm_checked']} enqueued={summary['enqueued']}"
                    )

                    now_utc = datetime.now(timezone.utc)
                    if last_cleanup_at is None or (now_utc - last_cleanup_at) >= timedelta(hours=24):
                        deleted = await storage.cleanup_old_vacancies(retention_days=30)
                        last_cleanup_at = now_utc
                        if deleted:
                            logger.info(f"[vacancies] Cleaned up {deleted} vacancies older than 30 days.")
                consecutive_errors = 0
            except asyncio.CancelledError:
                logger.info("[vacancies] Ingest background loop stopped.")
                raise
            except Exception as exc:
                consecutive_errors += 1
                sleep_for = min(base_interval * (2 ** min(consecutive_errors, 3)), 3600)
                _record_error(f"ingest_loop: {exc}")
                logger.exception(
                    f"[vacancies] Error in ingest loop (streak={consecutive_errors}), retry in {sleep_for}s: {exc}"
                )

            try:
                await asyncio.sleep(sleep_for)
            except asyncio.CancelledError:
                logger.info("[vacancies] Ingest background loop stopped during sleep.")
                raise


async def run_daily_digest_cycle(
    bot: Bot,
    storage: VacancyStorage,
    *,
    now_utc: Optional[datetime] = None,
    digest_hour_utc: int = 15,
) -> Dict[str, int]:
    """Send daily top-5 verified clean vacancies digest after 15:00 UTC (18:00 MSK), at most once per UTC day."""
    stats: Dict[str, int] = {
        "users_checked": 0,
        "sent": 0,
        "skipped_disabled": 0,
        "skipped_already_sent": 0,
        "skipped_no_matches": 0,
        "errors": 0,
    }
    current_utc = now_utc or datetime.now(timezone.utc)
    if current_utc.hour < int(digest_hour_utc):
        return stats

    today_utc = current_utc.date()
    users_with_filters = await storage.list_active_approved_users_with_filters()
    eligible = []
    for user, user_filter in users_with_filters:
        stats["users_checked"] += 1
        if not getattr(user, "digest_enabled", True):
            stats["skipped_disabled"] += 1
            continue
        if getattr(user, "last_digest_day", None) == today_utc:
            stats["skipped_already_sent"] += 1
            continue
        eligible.append((user, user_filter))

    if not eligible:
        return stats

    candidates = await storage.list_recent_verified_clean_vacancies(
        hours=24, limit=100, now_utc=current_utc
    )
    if not candidates:
        stats["skipped_no_matches"] += len(eligible)
        return stats

    for user, user_filter in eligible:
        matched: List[NormalizedVacancy] = []
        for vac in candidates:
            if match_vacancy_for_user(vac, user, user_filter):
                matched.append(vac)
                if len(matched) >= 5:
                    break
        if not matched:
            stats["skipped_no_matches"] += 1
            continue

        digest_text = build_daily_digest_text(matched)
        try:
            await safe_send_message(
                bot,
                chat_id=user.telegram_id,
                text=digest_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            await storage.mark_user_digest_day(user.telegram_id, today_utc)
            stats["sent"] += 1
        except TelegramForbiddenError:
            await storage.update_user_settings(user.telegram_id, is_active=False)
            stats["errors"] += 1
        except Exception as exc:
            logger.warning(f"[vacancies] Daily digest send failed for {user.telegram_id}: {exc}")
            stats["errors"] += 1

    return stats


async def vacancy_dispatch_loop(bot: Bot, interval_sec: int = 15) -> None:
    """Background loop draining pending DM deliveries every `interval_sec` seconds."""
    logger.info(f"[vacancies] Dispatch background loop started (interval={interval_sec}s).")
    last_expire_at: Optional[datetime] = None
    last_digest_check_at: Optional[datetime] = None
    while True:
        try:
            storage = get_vacancy_storage()
            if storage is not None and settings.VACANCY_MODULE_ENABLED:
                now_utc = datetime.now(timezone.utc)
                if (
                    hasattr(storage, "expire_overdue_pro_plans")
                    and (last_expire_at is None or (now_utc - last_expire_at) >= timedelta(minutes=5))
                ):
                    expired_cnt = await storage.expire_overdue_pro_plans(now_utc=now_utc)
                    last_expire_at = now_utc
                    if expired_cnt:
                        logger.info(f"[vacancies] Expired {expired_cnt} overdue Pro plan(s) -> free.")
                if (
                    hasattr(storage, "list_recent_verified_clean_vacancies")
                    and (last_digest_check_at is None or (now_utc - last_digest_check_at) >= timedelta(minutes=5))
                ):
                    digest_stats = await run_daily_digest_cycle(bot, storage, now_utc=now_utc)
                    last_digest_check_at = now_utc
                    if digest_stats["sent"]:
                        logger.info(
                            f"[vacancies] Daily digest sent to {digest_stats['sent']} user(s)."
                        )
                stats = await dispatch_pending_deliveries(bot, storage, limit=40)
                VACANCY_STATS["last_dispatch_at"] = datetime.now(timezone.utc)
                VACANCY_STATS["dm_sent_total"] = int(VACANCY_STATS.get("dm_sent_total", 0)) + stats["sent"]
                VACANCY_STATS["dm_failed_total"] = int(VACANCY_STATS.get("dm_failed_total", 0)) + stats["failed"]
                VACANCY_STATS["dm_blocked_total"] = int(VACANCY_STATS.get("dm_blocked_total", 0)) + stats["blocked"]
                VACANCY_STATS["dm_quiet_deferred"] = stats["quiet_deferred"]
        except asyncio.CancelledError:
            logger.info("[vacancies] Dispatch background loop stopped.")
            raise
        except Exception as exc:
            _record_error(f"dispatch_loop: {exc}")
            logger.exception(f"[vacancies] Error in dispatch loop: {exc}")

        try:
            await asyncio.sleep(interval_sec)
        except asyncio.CancelledError:
            logger.info("[vacancies] Dispatch background loop stopped during sleep.")
            raise
