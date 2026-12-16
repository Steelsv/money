from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Set, Tuple

from src.vacancies.models import NormalizedVacancy

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def normalize_username(username: Optional[str]) -> Optional[str]:
    """Normalize Telegram username to lowercase without leading '@'."""
    if not username:
        return None
    cleaned = username.strip().lstrip("@").lower()
    return cleaned or None


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Ensure datetime is timezone-aware UTC for PostgreSQL TIMESTAMPTZ columns."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class VacUser:
    telegram_id: int
    username: Optional[str] = None
    full_name: Optional[str] = None
    role: str = "user"
    access_status: str = "pending"
    is_active: bool = True
    tz_offset_hours: int = 3
    quiet_start_hour: Optional[int] = 23
    quiet_end_hour: Optional[int] = 8
    plan: str = "free"
    plan_expires_at: Optional[datetime] = None
    admin_notified: bool = False
    last_limit_notice_day: Optional[date] = None
    digest_enabled: bool = True
    last_digest_day: Optional[date] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class PendingTeaser:
    id: int
    url_hash: str
    payload_json: str
    publish_at: datetime
    status: str = "pending"
    attempts: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


DEFAULT_FILTER_CATEGORIES: Tuple[str, ...] = (
    "support_chat",
    "moderator",
    "assistant",
)

DEFAULT_USER_FILTER_VALUES: Dict[str, Any] = {
    "categories": list(DEFAULT_FILTER_CATEGORIES),
    "include_keywords": [],
    "exclude_keywords": [],
    "min_salary_rub": 0,
    "include_no_salary": True,
    "strict_remote_only": True,
    "no_calls": True,
    "no_sales": True,
    "no_experience_only": True,
    "min_quality_score": 35,
}


@dataclass
class VacUserFilter:
    user_id: int
    id: Optional[int] = None
    categories: List[str] = field(default_factory=lambda: list(DEFAULT_FILTER_CATEGORIES))
    include_keywords: List[str] = field(default_factory=list)
    exclude_keywords: List[str] = field(default_factory=list)
    min_salary_rub: int = 0
    include_no_salary: bool = True
    strict_remote_only: bool = True
    no_calls: bool = True
    no_sales: bool = True
    no_experience_only: bool = True
    min_quality_score: int = 35
    region_note: str = "РФ"
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class AccessDecision:
    user: VacUser
    access_status: str
    should_notify_admin: bool
    user_filter: Optional[VacUserFilter] = None


@dataclass
class BlocklistRule:
    rule_type: str  # "employer_id" | "employer_regex" | "text_regex" | "tg_channel"
    pattern: str
    reason: str = ""
    added_by: Optional[int] = None


_UNSET: Any = object()

_ALLOWED_FILTER_FIELDS: Set[str] = {
    "categories",
    "include_keywords",
    "exclude_keywords",
    "min_salary_rub",
    "include_no_salary",
    "strict_remote_only",
    "no_calls",
    "no_sales",
    "no_experience_only",
    "min_quality_score",
    "region_note",
}


@dataclass
class PendingDelivery:
    delivery_id: int
    user_id: int
    vacancy_id: int
    tz_offset_hours: int
    quiet_start_hour: Optional[int]
    quiet_end_hour: Optional[int]
    vacancy: NormalizedVacancy
    user_plan: str = "free"
    user_plan_expires_at: Optional[datetime] = None
    user_role: str = "user"
    user_username: Optional[str] = None
    user_last_limit_notice_day: Optional[date] = None


class VacancyStorage(Protocol):
    async def init(self) -> None: ...
    async def close(self) -> None: ...
    async def get_setting(self, key: str, default: str = "") -> str: ...
    async def set_setting(self, key: str, value: str) -> None: ...
    async def get_user(self, telegram_id: int) -> Optional[VacUser]: ...
    async def get_user_by_username(self, username: str) -> Optional[VacUser]: ...
    async def upsert_user(
        self,
        telegram_id: int,
        username: Optional[str] = None,
        full_name: Optional[str] = None,
        role: str = "user",
        access_status: str = "pending",
    ) -> VacUser: ...
    async def set_user_access(
        self,
        telegram_id: int,
        access_status: str,
        role: Optional[str] = None,
    ) -> Optional[VacUser]: ...
    async def mark_admin_notified(self, telegram_id: int) -> None: ...
    async def list_users(self, limit: int = 20) -> List[VacUser]: ...
    async def count_users_by_status(self) -> Dict[str, int]: ...
    async def add_invite(self, username: str, granted_by: int) -> str: ...
    async def consume_invite(self, username: str) -> bool: ...
    async def delete_invite(self, username: str) -> bool: ...
    async def list_invites(self) -> List[Dict[str, Any]]: ...
    async def add_preapproved_username(self, username: str, added_by: int) -> str: ...
    async def remove_preapproved_username(self, username: str) -> bool: ...
    async def is_preapproved_username(self, username: str) -> bool: ...
    async def list_preapproved_usernames(self) -> List[str]: ...
    async def ensure_default_filter(self, user_id: int) -> VacUserFilter: ...
    async def get_user_filter(self, user_id: int) -> Optional[VacUserFilter]: ...
    async def get_known_external_ids(self, source: str, external_ids: List[str]) -> Set[str]: ...
    async def get_blocked_employer_ids(self) -> Set[str]: ...
    async def add_blocklist_rule(
        self,
        rule_type: str,
        pattern: str,
        reason: str = "",
        added_by: Optional[int] = None,
    ) -> None: ...
    async def list_blocklist_rules(
        self,
        rule_type: Optional[str] = None,
    ) -> List[BlocklistRule]: ...
    async def remove_blocklist_rule(self, rule_type: str, pattern: str) -> bool: ...
    async def save_vacancies(self, vacancies: List[NormalizedVacancy]) -> int: ...
    async def exists_content_hash(self, content_hash: str, hours: int = 72) -> bool: ...
    async def get_existing_content_hashes(self, content_hashes: List[str], hours: int = 72) -> Set[str]: ...
    async def count_recent_by_employer(self, employer_id: str, hours: int = 48) -> int: ...
    async def count_recent_by_employers(self, employer_ids: List[str], hours: int = 48) -> Dict[str, int]: ...
    async def list_recent_vacancies(
        self,
        limit: int = 10,
        source: Optional[str] = None,
    ) -> List[NormalizedVacancy]: ...
    async def list_recent_external_ids(
        self,
        source: str,
        limit: int = 500,
    ) -> Set[str]: ...
    async def update_user_filter(self, user_id: int, **fields: Any) -> VacUserFilter: ...
    async def update_user_settings(
        self,
        telegram_id: int,
        *,
        is_active: Optional[bool] = None,
        tz_offset_hours: Optional[int] = None,
        quiet_start_hour: Any = _UNSET,
        quiet_end_hour: Any = _UNSET,
        digest_enabled: Optional[bool] = None,
    ) -> Optional[VacUser]: ...
    async def list_active_approved_users_with_filters(self) -> List[Tuple[VacUser, VacUserFilter]]: ...
    async def save_vacancies_returning(
        self,
        vacancies: List[NormalizedVacancy],
    ) -> List[Tuple[int, NormalizedVacancy]]: ...
    async def get_vacancy_by_id(self, vacancy_id: int) -> Optional[NormalizedVacancy]: ...
    async def enqueue_deliveries(self, pairs: List[Tuple[int, int]]) -> int: ...
    async def fetch_pending_deliveries(self, limit: int = 50) -> List[PendingDelivery]: ...
    async def mark_delivery_sent(self, delivery_id: int) -> None: ...
    async def mark_delivery_failed(self, delivery_id: int, error_text: str) -> None: ...
    async def mark_delivery_skipped_limit(self, delivery_id: int) -> None: ...
    async def mark_user_limit_notice_day(self, telegram_id: int, day_utc: date) -> None: ...
    async def mark_user_digest_day(self, telegram_id: int, day_utc: date) -> None: ...
    async def list_recent_verified_clean_vacancies(
        self,
        hours: int = 24,
        limit: int = 100,
        now_utc: Optional[datetime] = None,
    ) -> List[NormalizedVacancy]: ...
    async def set_delivery_feedback(
        self,
        delivery_id: int,
        user_id: int,
        feedback: str,
    ) -> Optional[PendingDelivery]: ...
    async def cleanup_old_vacancies(self, retention_days: int = 30) -> int: ...
    async def purge_vacancies(self) -> int: ...
    async def load_fl_seen_hashes(self, limit: int = 5000) -> Set[str]: ...
    async def save_fl_seen_hashes(
        self,
        hashes: Set[str],
        max_keep: int = 5000,
        sources_by_hash: Optional[Dict[str, str]] = None,
    ) -> None: ...
    async def load_recent_fl_content_hashes(
        self,
        hours: int = 72,
        limit: int = 5000,
    ) -> Set[str]: ...
    async def save_fl_content_hashes(
        self,
        hashes: Set[str],
        sources_by_hash: Optional[Dict[str, str]] = None,
        max_keep_hours: int = 168,
    ) -> None: ...
    async def count_pending_teasers_by_status(self) -> Dict[str, int]: ...
    async def get_source_analytics_7d(self, days: int = 7) -> Dict[str, Any]: ...
    async def enqueue_pending_teaser(
        self,
        url_hash: str,
        payload_json: str,
        publish_at: datetime,
    ) -> None: ...
    async def fetch_due_pending_teasers(
        self,
        now_utc: Optional[datetime] = None,
        limit: int = 20,
    ) -> List[PendingTeaser]: ...
    async def mark_pending_teaser_sent(self, teaser_id: int) -> None: ...
    async def mark_pending_teaser_failed(self, teaser_id: int, max_attempts: int = 3) -> int: ...
    async def get_llm_daily_usage(self, day_utc: date) -> int: ...
    async def increment_llm_daily_usage(self, day_utc: date) -> int: ...
    async def get_llm_model_daily_usage(self, day_utc: date, model: str) -> int: ...
    async def increment_llm_model_daily_usage(self, day_utc: date, model: str) -> int: ...
    async def record_fl_payment(
        self,
        user_id: int,
        payload: Optional[str],
        amount: int,
        currency: str = "XTR",
        status: str = "completed",
    ) -> None: ...
    async def activate_vacancy_pro_plan(
        self,
        telegram_id: int,
        days: int,
        payment_payload: str,
        amount_xtr: int,
    ) -> Optional[VacUser]: ...
    async def expire_overdue_pro_plans(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int: ...
    async def count_active_pro_users(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int: ...
    async def count_user_sent_deliveries_today(
        self,
        user_id: int,
        now_utc: Optional[datetime] = None,
    ) -> int: ...


class PostgresVacancyStorage:
    """PostgreSQL storage backed by asyncpg (compatible with Supabase Transaction Pooler)."""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self._pool: Any = None

    def _require_pool(self) -> Any:
        if self._pool is None:
            raise RuntimeError("PostgresVacancyStorage is not initialized. Call init() first.")
        return self._pool

    @staticmethod
    def _row_to_user(row: Any) -> VacUser:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        return VacUser(
            telegram_id=int(row["telegram_id"]),
            username=row["username"],
            full_name=row["full_name"],
            role=row["role"],
            access_status=row["access_status"],
            is_active=bool(row["is_active"]),
            tz_offset_hours=int(row["tz_offset_hours"]),
            quiet_start_hour=row["quiet_start_hour"],
            quiet_end_hour=row["quiet_end_hour"],
            plan=row["plan"],
            plan_expires_at=row["plan_expires_at"],
            admin_notified=bool(row["admin_notified"]),
            last_limit_notice_day=row["last_limit_notice_day"] if "last_limit_notice_day" in keys else None,
            digest_enabled=bool(row["digest_enabled"]) if "digest_enabled" in keys and row["digest_enabled"] is not None else True,
            last_digest_day=row["last_digest_day"] if "last_digest_day" in keys else None,
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_filter(row: Any) -> VacUserFilter:
        return VacUserFilter(
            id=int(row["id"]),
            user_id=int(row["user_id"]),
            categories=list(row["categories"] or []),
            include_keywords=list(row["include_keywords"] or []),
            exclude_keywords=list(row["exclude_keywords"] or []),
            min_salary_rub=int(row["min_salary_rub"]),
            include_no_salary=bool(row["include_no_salary"]),
            strict_remote_only=bool(row["strict_remote_only"]),
            no_calls=bool(row["no_calls"]),
            no_sales=bool(row["no_sales"]),
            no_experience_only=bool(row["no_experience_only"]) if "no_experience_only" in row else False,
            min_quality_score=int(row["min_quality_score"]) if "min_quality_score" in row else 0,
            region_note=str(row["region_note"]),
            updated_at=row["updated_at"],
        )

    async def init(self) -> None:
        import asyncpg

        pool_kwargs: Dict[str, Any] = {
            "dsn": self.dsn,
            "min_size": 1,
            "max_size": 5,
            "statement_cache_size": 0,
        }
        dsn_lower = (self.dsn or "").lower()
        if "supabase.com" in dsn_lower and "sslmode=" not in dsn_lower:
            pool_kwargs["ssl"] = "require"

        self._pool = await asyncpg.create_pool(**pool_kwargs)
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        async with self._pool.acquire() as conn:
            await conn.execute(schema_sql)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def get_setting(self, key: str, default: str = "") -> str:
        pool = self._require_pool()
        row = await pool.fetchrow("SELECT value FROM vac_system_settings WHERE key = $1", key)
        return str(row["value"]) if row else default

    async def set_setting(self, key: str, value: str) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO vac_system_settings (key, value, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (key) DO UPDATE SET
                value = EXCLUDED.value,
                updated_at = NOW()
            """,
            key,
            value,
        )

    async def get_user(self, telegram_id: int) -> Optional[VacUser]:
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT * FROM vac_users WHERE telegram_id = $1",
            telegram_id,
        )
        return self._row_to_user(row) if row else None

    async def get_user_by_username(self, username: str) -> Optional[VacUser]:
        norm = normalize_username(username)
        if not norm:
            return None
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT * FROM vac_users WHERE LOWER(username) = $1 LIMIT 1",
            norm,
        )
        return self._row_to_user(row) if row else None

    async def upsert_user(
        self,
        telegram_id: int,
        username: Optional[str] = None,
        full_name: Optional[str] = None,
        role: str = "user",
        access_status: str = "pending",
    ) -> VacUser:
        pool = self._require_pool()
        norm_username = normalize_username(username)
        row = await pool.fetchrow(
            """
            INSERT INTO vac_users (telegram_id, username, full_name, role, access_status)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (telegram_id) DO UPDATE SET
                username = COALESCE(EXCLUDED.username, vac_users.username),
                full_name = COALESCE(EXCLUDED.full_name, vac_users.full_name),
                role = EXCLUDED.role,
                access_status = EXCLUDED.access_status
            RETURNING *
            """,
            telegram_id,
            norm_username,
            full_name,
            role,
            access_status,
        )
        return self._row_to_user(row)

    async def set_user_access(
        self,
        telegram_id: int,
        access_status: str,
        role: Optional[str] = None,
    ) -> Optional[VacUser]:
        pool = self._require_pool()
        if role is not None:
            row = await pool.fetchrow(
                """
                UPDATE vac_users
                SET access_status = $2, role = $3
                WHERE telegram_id = $1
                RETURNING *
                """,
                telegram_id,
                access_status,
                role,
            )
        else:
            row = await pool.fetchrow(
                """
                UPDATE vac_users
                SET access_status = $2
                WHERE telegram_id = $1
                RETURNING *
                """,
                telegram_id,
                access_status,
            )
        return self._row_to_user(row) if row else None

    async def mark_admin_notified(self, telegram_id: int) -> None:
        pool = self._require_pool()
        await pool.execute(
            "UPDATE vac_users SET admin_notified = TRUE WHERE telegram_id = $1",
            telegram_id,
        )

    async def list_users(self, limit: int = 20) -> List[VacUser]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT * FROM vac_users ORDER BY created_at DESC LIMIT $1",
            limit,
        )
        return [self._row_to_user(r) for r in rows]

    async def count_users_by_status(self) -> Dict[str, int]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT access_status, COUNT(*) AS cnt FROM vac_users GROUP BY access_status"
        )
        counts = {"approved": 0, "pending": 0, "banned": 0}
        for row in rows:
            counts[str(row["access_status"])] = int(row["cnt"])
        return counts

    async def add_invite(self, username: str, granted_by: int) -> str:
        norm = normalize_username(username)
        if not norm:
            raise ValueError("Username cannot be empty")
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO vac_access_invites (username, granted_by)
            VALUES ($1, $2)
            ON CONFLICT (username) DO UPDATE SET
                granted_by = EXCLUDED.granted_by,
                created_at = NOW()
            """,
            norm,
            granted_by,
        )
        return norm

    async def consume_invite(self, username: str) -> bool:
        norm = normalize_username(username)
        if not norm:
            return False
        pool = self._require_pool()
        row = await pool.fetchrow(
            "DELETE FROM vac_access_invites WHERE username = $1 RETURNING username",
            norm,
        )
        return row is not None

    async def delete_invite(self, username: str) -> bool:
        return await self.consume_invite(username)

    async def list_invites(self) -> List[Dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT username, granted_by, created_at FROM vac_access_invites ORDER BY created_at DESC"
        )
        return [dict(r) for r in rows]

    async def add_preapproved_username(self, username: str, added_by: int) -> str:
        norm = normalize_username(username)
        if not norm:
            raise ValueError("Username cannot be empty")
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO vac_preapproved_usernames (username, added_by)
            VALUES ($1, $2)
            ON CONFLICT (username) DO UPDATE SET
                added_by = EXCLUDED.added_by,
                created_at = NOW()
            """,
            norm,
            int(added_by),
        )
        return norm

    async def remove_preapproved_username(self, username: str) -> bool:
        norm = normalize_username(username)
        if not norm:
            return False
        pool = self._require_pool()
        row = await pool.fetchrow(
            "DELETE FROM vac_preapproved_usernames WHERE username = $1 RETURNING username",
            norm,
        )
        return row is not None

    async def is_preapproved_username(self, username: str) -> bool:
        norm = normalize_username(username)
        if not norm:
            return False
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT 1 FROM vac_preapproved_usernames WHERE username = $1 LIMIT 1",
            norm,
        )
        return row is not None

    async def list_preapproved_usernames(self) -> List[str]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT username FROM vac_preapproved_usernames ORDER BY created_at DESC"
        )
        return [str(r["username"]) for r in rows if r["username"]]

    async def ensure_default_filter(self, user_id: int) -> VacUserFilter:
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO vac_user_filters (
                user_id, categories, strict_remote_only, no_calls, no_sales,
                no_experience_only, min_quality_score
            )
            VALUES ($1, $2::text[], TRUE, TRUE, TRUE, TRUE, 35)
            ON CONFLICT (user_id) DO NOTHING
            """,
            user_id,
            list(DEFAULT_FILTER_CATEGORIES),
        )
        row = await pool.fetchrow(
            "SELECT * FROM vac_user_filters WHERE user_id = $1",
            user_id,
        )
        return self._row_to_filter(row)

    async def get_user_filter(self, user_id: int) -> Optional[VacUserFilter]:
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT * FROM vac_user_filters WHERE user_id = $1",
            user_id,
        )
        return self._row_to_filter(row) if row else None

    @staticmethod
    def _parse_json_str_list(raw: Any) -> List[str]:
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                return [str(x) for x in parsed] if isinstance(parsed, list) else []
            except Exception:
                return []
        if isinstance(raw, list):
            return [str(x) for x in raw]
        return []

    @classmethod
    def _row_to_vacancy(cls, row: Any) -> NormalizedVacancy:
        reasons = cls._parse_json_str_list(row["bait_reasons"])
        highlights = (
            cls._parse_json_str_list(row["quality_highlights"])
            if "quality_highlights" in row
            else []
        )

        return NormalizedVacancy(
            source=str(row["source"]),
            external_id=str(row["external_id"]),
            content_hash=str(row["content_hash"]),
            title=str(row["title"]),
            employer_id=row["employer_id"],
            employer_name=row["employer_name"],
            salary_from=row["salary_from"],
            salary_to=row["salary_to"],
            currency=str(row["currency"] or "RUR"),
            city_or_region=row["city_or_region"],
            url=str(row["url"]),
            description_clean=str(row["description_clean"]),
            categories=list(row["categories"] or []),
            work_format_ids=list(row["work_format_ids"] or []) if "work_format_ids" in row else [],
            published_at=row["published_at"],
            has_calls=bool(row["has_calls"]),
            has_sales=bool(row["has_sales"]),
            is_courier_or_field=bool(row["is_courier_or_field"]),
            bait_score=int(row["bait_score"]),
            bait_verdict=str(row["bait_verdict"]),
            bait_reasons=reasons,
            llm_checked=bool(row["llm_checked"]),
            experience_level=str(row["experience_level"] or "unknown") if "experience_level" in row else "unknown",
            no_experience_ok=bool(row["no_experience_ok"]) if "no_experience_ok" in row else False,
            requires_portfolio=bool(row["requires_portfolio"]) if "requires_portfolio" in row else False,
            quality_score=int(row["quality_score"] or 0) if "quality_score" in row else 0,
            quality_highlights=highlights,
            summary_clean=str(row["summary_clean"] or "") if "summary_clean" in row else "",
        )

    async def get_known_external_ids(self, source: str, external_ids: List[str]) -> Set[str]:
        if not external_ids:
            return set()
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT external_id FROM vac_vacancies
            WHERE source = $1 AND external_id = ANY($2::text[])
            """,
            source,
            list(external_ids),
        )
        return {str(r["external_id"]) for r in rows}

    async def get_blocked_employer_ids(self) -> Set[str]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT pattern FROM vac_global_blocklist WHERE rule_type = 'employer_id'"
        )
        return {str(r["pattern"]) for r in rows if r["pattern"]}

    async def add_blocklist_rule(
        self,
        rule_type: str,
        pattern: str,
        reason: str = "",
        added_by: Optional[int] = None,
    ) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO vac_global_blocklist (rule_type, pattern, reason, added_by)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (rule_type, pattern) DO UPDATE SET
                reason = EXCLUDED.reason,
                added_by = EXCLUDED.added_by
            """,
            rule_type.strip(),
            pattern.strip(),
            reason,
            added_by,
        )

    async def list_blocklist_rules(
        self,
        rule_type: Optional[str] = None,
    ) -> List[BlocklistRule]:
        pool = self._require_pool()
        if rule_type:
            rows = await pool.fetch(
                """
                SELECT rule_type, pattern, reason, added_by
                FROM vac_global_blocklist
                WHERE rule_type = $1
                ORDER BY created_at DESC, id DESC
                """,
                rule_type.strip(),
            )
        else:
            rows = await pool.fetch(
                """
                SELECT rule_type, pattern, reason, added_by
                FROM vac_global_blocklist
                ORDER BY created_at DESC, id DESC
                """
            )
        return [
            BlocklistRule(
                rule_type=str(r["rule_type"]),
                pattern=str(r["pattern"]),
                reason=str(r["reason"] or ""),
                added_by=int(r["added_by"]) if r["added_by"] is not None else None,
            )
            for r in rows
        ]

    async def remove_blocklist_rule(self, rule_type: str, pattern: str) -> bool:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            DELETE FROM vac_global_blocklist
            WHERE rule_type = $1 AND pattern = $2
            RETURNING id
            """,
            rule_type.strip(),
            pattern.strip(),
        )
        return row is not None

    async def save_vacancies(self, vacancies: List[NormalizedVacancy]) -> int:
        saved = await self.save_vacancies_returning(vacancies)
        return len(saved)

    async def save_vacancies_returning(
        self,
        vacancies: List[NormalizedVacancy],
    ) -> List[Tuple[int, NormalizedVacancy]]:
        if not vacancies:
            return []
        pool = self._require_pool()
        saved: List[Tuple[int, NormalizedVacancy]] = []
        async with pool.acquire() as conn:
            for v in vacancies:
                row = await conn.fetchrow(
                    """
                    INSERT INTO vac_vacancies (
                        source, external_id, content_hash, title,
                        employer_id, employer_name, salary_from, salary_to, currency,
                        city_or_region, url, description_clean, categories, work_format_ids,
                        has_calls, has_sales, is_courier_or_field,
                        bait_score, bait_verdict, bait_reasons, llm_checked,
                        experience_level, no_experience_ok, requires_portfolio,
                        quality_score, quality_highlights, summary_clean,
                        published_at
                    ) VALUES (
                        $1, $2, $3, $4,
                        $5, $6, $7, $8, $9,
                        $10, $11, $12, $13, $14,
                        $15, $16, $17,
                        $18, $19, $20::jsonb, $21,
                        $22, $23, $24,
                        $25, $26::jsonb, $27,
                        $28
                    )
                    ON CONFLICT (source, external_id) DO NOTHING
                    RETURNING id
                    """,
                    v.source,
                    v.external_id,
                    v.content_hash,
                    v.title,
                    v.employer_id,
                    v.employer_name,
                    v.salary_from,
                    v.salary_to,
                    v.currency,
                    v.city_or_region,
                    v.url,
                    v.description_clean,
                    list(v.categories or []),
                    list(v.work_format_ids or []),
                    bool(v.has_calls),
                    bool(v.has_sales),
                    bool(v.is_courier_or_field),
                    int(v.bait_score),
                    v.bait_verdict,
                    json.dumps(list(v.bait_reasons or []), ensure_ascii=False),
                    bool(v.llm_checked),
                    str(v.experience_level or "unknown"),
                    bool(v.no_experience_ok),
                    bool(v.requires_portfolio),
                    int(v.quality_score),
                    json.dumps(list(v.quality_highlights or []), ensure_ascii=False),
                    str(v.summary_clean or ""),
                    _ensure_utc(v.published_at),
                )
                if row is not None:
                    saved.append((int(row["id"]), v))
        return saved

    async def exists_content_hash(self, content_hash: str, hours: int = 72) -> bool:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT 1 FROM vac_vacancies
            WHERE content_hash = $1
              AND created_at >= NOW() - make_interval(hours => $2::int)
            LIMIT 1
            """,
            content_hash,
            int(hours),
        )
        return row is not None

    async def get_existing_content_hashes(
        self,
        content_hashes: List[str],
        hours: int = 72,
    ) -> Set[str]:
        unique = list({h for h in content_hashes if h})
        if not unique:
            return set()
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT DISTINCT content_hash FROM vac_vacancies
            WHERE content_hash = ANY($1::text[])
              AND created_at >= NOW() - make_interval(hours => $2::int)
            """,
            unique,
            int(hours),
        )
        return {str(r["content_hash"]) for r in rows if r["content_hash"]}

    async def count_recent_by_employer(self, employer_id: str, hours: int = 48) -> int:
        if not employer_id:
            return 0
        pool = self._require_pool()
        val = await pool.fetchval(
            """
            SELECT COUNT(*) FROM vac_vacancies
            WHERE employer_id = $1
              AND created_at >= NOW() - make_interval(hours => $2::int)
            """,
            employer_id,
            int(hours),
        )
        return int(val or 0)

    async def count_recent_by_employers(
        self,
        employer_ids: List[str],
        hours: int = 48,
    ) -> Dict[str, int]:
        unique = list({eid for eid in employer_ids if eid})
        if not unique:
            return {}
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT employer_id, COUNT(*) AS cnt FROM vac_vacancies
            WHERE employer_id = ANY($1::text[])
              AND created_at >= NOW() - make_interval(hours => $2::int)
            GROUP BY employer_id
            """,
            unique,
            int(hours),
        )
        return {str(r["employer_id"]): int(r["cnt"]) for r in rows if r["employer_id"]}

    async def list_recent_vacancies(
        self,
        limit: int = 10,
        source: Optional[str] = None,
    ) -> List[NormalizedVacancy]:
        pool = self._require_pool()
        if source:
            rows = await pool.fetch(
                """
                SELECT * FROM vac_vacancies
                WHERE source = $1
                ORDER BY created_at DESC, id DESC
                LIMIT $2
                """,
                source,
                limit,
            )
        else:
            rows = await pool.fetch(
                """
                SELECT * FROM vac_vacancies
                ORDER BY created_at DESC, id DESC
                LIMIT $1
                """,
                limit,
            )
        return [self._row_to_vacancy(r) for r in rows]

    async def list_recent_external_ids(
        self,
        source: str,
        limit: int = 500,
    ) -> Set[str]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT external_id FROM vac_vacancies
            WHERE source = $1
            ORDER BY created_at DESC, id DESC
            LIMIT $2
            """,
            source,
            limit,
        )
        return {str(r["external_id"]) for r in rows if r["external_id"]}

    async def update_user_filter(self, user_id: int, **fields: Any) -> VacUserFilter:
        await self.ensure_default_filter(user_id)
        updates = {k: v for k, v in fields.items() if k in _ALLOWED_FILTER_FIELDS}
        if not updates:
            return await self.ensure_default_filter(user_id)
        pool = self._require_pool()
        set_clauses: List[str] = []
        values: List[Any] = [user_id]
        idx = 2
        for key, val in updates.items():
            if key in ("categories", "include_keywords", "exclude_keywords"):
                val = list(val or [])
            set_clauses.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1
        set_clauses.append("updated_at = NOW()")
        query = (
            f"UPDATE vac_user_filters SET {', '.join(set_clauses)} "
            f"WHERE user_id = $1 RETURNING *"
        )
        row = await pool.fetchrow(query, *values)
        return self._row_to_filter(row)

    async def update_user_settings(
        self,
        telegram_id: int,
        *,
        is_active: Optional[bool] = None,
        tz_offset_hours: Optional[int] = None,
        quiet_start_hour: Any = _UNSET,
        quiet_end_hour: Any = _UNSET,
        digest_enabled: Optional[bool] = None,
    ) -> Optional[VacUser]:
        pool = self._require_pool()
        set_clauses: List[str] = []
        values: List[Any] = [telegram_id]
        idx = 2
        if is_active is not None:
            set_clauses.append(f"is_active = ${idx}")
            values.append(bool(is_active))
            idx += 1
        if tz_offset_hours is not None:
            set_clauses.append(f"tz_offset_hours = ${idx}")
            values.append(int(tz_offset_hours))
            idx += 1
        if quiet_start_hour is not _UNSET:
            set_clauses.append(f"quiet_start_hour = ${idx}")
            values.append(None if quiet_start_hour is None else int(quiet_start_hour))
            idx += 1
        if quiet_end_hour is not _UNSET:
            set_clauses.append(f"quiet_end_hour = ${idx}")
            values.append(None if quiet_end_hour is None else int(quiet_end_hour))
            idx += 1
        if digest_enabled is not None:
            set_clauses.append(f"digest_enabled = ${idx}")
            values.append(bool(digest_enabled))
            idx += 1
        if not set_clauses:
            return await self.get_user(telegram_id)
        query = (
            f"UPDATE vac_users SET {', '.join(set_clauses)} "
            f"WHERE telegram_id = $1 RETURNING *"
        )
        row = await pool.fetchrow(query, *values)
        return self._row_to_user(row) if row else None

    async def list_active_approved_users_with_filters(self) -> List[Tuple[VacUser, VacUserFilter]]:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO vac_user_filters (user_id)
                SELECT telegram_id FROM vac_users
                WHERE access_status = 'approved' AND is_active = TRUE
                ON CONFLICT (user_id) DO NOTHING
                """
            )
            rows = await conn.fetch(
                """
                SELECT
                    u.telegram_id, u.username, u.full_name, u.role, u.access_status,
                    u.is_active, u.tz_offset_hours, u.quiet_start_hour, u.quiet_end_hour,
                    u.plan, u.plan_expires_at, u.admin_notified,
                    u.last_limit_notice_day, u.digest_enabled, u.last_digest_day,
                    u.created_at,
                    f.id AS filter_id, f.user_id AS filter_user_id,
                    f.categories, f.include_keywords, f.exclude_keywords,
                    f.min_salary_rub, f.include_no_salary, f.strict_remote_only,
                    f.no_calls, f.no_sales, f.no_experience_only, f.min_quality_score,
                    f.region_note, f.updated_at AS filter_updated_at
                FROM vac_users u
                JOIN vac_user_filters f ON f.user_id = u.telegram_id
                WHERE u.access_status = 'approved' AND u.is_active = TRUE
                ORDER BY u.telegram_id ASC
                """
            )
        result: List[Tuple[VacUser, VacUserFilter]] = []
        for row in rows:
            user = self._row_to_user(row)
            user_filter = VacUserFilter(
                id=int(row["filter_id"]),
                user_id=int(row["filter_user_id"]),
                categories=list(row["categories"] or []),
                include_keywords=list(row["include_keywords"] or []),
                exclude_keywords=list(row["exclude_keywords"] or []),
                min_salary_rub=int(row["min_salary_rub"]),
                include_no_salary=bool(row["include_no_salary"]),
                strict_remote_only=bool(row["strict_remote_only"]),
                no_calls=bool(row["no_calls"]),
                no_sales=bool(row["no_sales"]),
                no_experience_only=bool(row["no_experience_only"]),
                min_quality_score=int(row["min_quality_score"]),
                region_note=str(row["region_note"]),
                updated_at=row["filter_updated_at"],
            )
            result.append((user, user_filter))
        return result

    async def get_vacancy_by_id(self, vacancy_id: int) -> Optional[NormalizedVacancy]:
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT * FROM vac_vacancies WHERE id = $1",
            vacancy_id,
        )
        return self._row_to_vacancy(row) if row else None

    async def enqueue_deliveries(self, pairs: List[Tuple[int, int]]) -> int:
        if not pairs:
            return 0
        pool = self._require_pool()
        user_ids = [int(uid) for uid, _ in pairs]
        vacancy_ids = [int(vid) for _, vid in pairs]
        rows = await pool.fetch(
            """
            INSERT INTO vac_deliveries (user_id, vacancy_id, status)
            SELECT u, v, 'pending'
            FROM unnest($1::bigint[], $2::bigint[]) AS t(u, v)
            ON CONFLICT (user_id, vacancy_id) DO NOTHING
            RETURNING id
            """,
            user_ids,
            vacancy_ids,
        )
        return len(rows)

    @classmethod
    def _row_to_pending_delivery(cls, row: Any) -> PendingDelivery:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        return PendingDelivery(
            delivery_id=int(row["delivery_id"]),
            user_id=int(row["delivery_user_id"]),
            vacancy_id=int(row["delivery_vacancy_id"]),
            tz_offset_hours=int(row["tz_offset_hours"]),
            quiet_start_hour=row["quiet_start_hour"],
            quiet_end_hour=row["quiet_end_hour"],
            vacancy=cls._row_to_vacancy(row),
            user_plan=str(row["user_plan"]) if "user_plan" in keys and row["user_plan"] else "free",
            user_plan_expires_at=row["user_plan_expires_at"] if "user_plan_expires_at" in keys else None,
            user_role=str(row["user_role"]) if "user_role" in keys and row["user_role"] else "user",
            user_username=row["user_username"] if "user_username" in keys else None,
            user_last_limit_notice_day=(
                row["user_last_limit_notice_day"] if "user_last_limit_notice_day" in keys else None
            ),
        )

    async def fetch_pending_deliveries(self, limit: int = 50) -> List[PendingDelivery]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT
                d.id AS delivery_id,
                d.user_id AS delivery_user_id,
                d.vacancy_id AS delivery_vacancy_id,
                u.tz_offset_hours,
                u.quiet_start_hour,
                u.quiet_end_hour,
                u.plan AS user_plan,
                u.plan_expires_at AS user_plan_expires_at,
                u.role AS user_role,
                u.username AS user_username,
                u.last_limit_notice_day AS user_last_limit_notice_day,
                v.*
            FROM vac_deliveries d
            JOIN vac_users u ON u.telegram_id = d.user_id
            JOIN vac_vacancies v ON v.id = d.vacancy_id
            WHERE d.status = 'pending'
              AND u.access_status = 'approved'
              AND u.is_active = TRUE
            ORDER BY d.created_at ASC, d.id ASC
            LIMIT $1
            """,
            limit,
        )
        return [self._row_to_pending_delivery(r) for r in rows]

    async def mark_delivery_sent(self, delivery_id: int) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE vac_deliveries
            SET status = 'sent', sent_at = NOW(), error_text = NULL
            WHERE id = $1
            """,
            delivery_id,
        )

    async def mark_delivery_failed(self, delivery_id: int, error_text: str) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE vac_deliveries
            SET status = 'failed', error_text = $2
            WHERE id = $1
            """,
            delivery_id,
            (error_text or "")[:500],
        )

    async def mark_delivery_skipped_limit(self, delivery_id: int) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE vac_deliveries
            SET status = 'skipped_limit', error_text = NULL
            WHERE id = $1
            """,
            delivery_id,
        )

    async def mark_user_limit_notice_day(self, telegram_id: int, day_utc: date) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE vac_users
            SET last_limit_notice_day = $2
            WHERE telegram_id = $1
            """,
            int(telegram_id),
            day_utc,
        )

    async def mark_user_digest_day(self, telegram_id: int, day_utc: date) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE vac_users
            SET last_digest_day = $2
            WHERE telegram_id = $1
            """,
            int(telegram_id),
            day_utc,
        )

    async def list_recent_verified_clean_vacancies(
        self,
        hours: int = 24,
        limit: int = 100,
        now_utc: Optional[datetime] = None,
    ) -> List[NormalizedVacancy]:
        pool = self._require_pool()
        ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        cutoff = ref - timedelta(hours=max(1, int(hours)))
        rows = await pool.fetch(
            """
            SELECT *
            FROM vac_vacancies
            WHERE bait_verdict = 'clean'
              AND llm_checked = TRUE
              AND created_at >= $1
            ORDER BY quality_score DESC, created_at DESC
            LIMIT $2
            """,
            cutoff,
            max(1, int(limit)),
        )
        return [self._row_to_vacancy(r) for r in rows]

    async def set_delivery_feedback(
        self,
        delivery_id: int,
        user_id: int,
        feedback: str,
    ) -> Optional[PendingDelivery]:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            UPDATE vac_deliveries
            SET user_feedback = $3
            WHERE id = $1 AND user_id = $2
            RETURNING id
            """,
            delivery_id,
            user_id,
            feedback,
        )
        if row is None:
            return None
        full_row = await pool.fetchrow(
            """
            SELECT
                d.id AS delivery_id,
                d.user_id AS delivery_user_id,
                d.vacancy_id AS delivery_vacancy_id,
                u.tz_offset_hours,
                u.quiet_start_hour,
                u.quiet_end_hour,
                v.*
            FROM vac_deliveries d
            JOIN vac_users u ON u.telegram_id = d.user_id
            JOIN vac_vacancies v ON v.id = d.vacancy_id
            WHERE d.id = $1 AND d.user_id = $2
            """,
            delivery_id,
            user_id,
        )
        return self._row_to_pending_delivery(full_row) if full_row else None

    async def cleanup_old_vacancies(self, retention_days: int = 30) -> int:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            DELETE FROM vac_vacancies
            WHERE created_at < NOW() - make_interval(days => $1::int)
            RETURNING id
            """,
            int(retention_days),
        )
        return len(rows)

    async def purge_vacancies(self) -> int:
        pool = self._require_pool()
        rows = await pool.fetch("DELETE FROM vac_vacancies RETURNING id")
        return len(rows)

    async def load_fl_seen_hashes(self, limit: int = 5000) -> Set[str]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT url_hash FROM fl_seen_hashes
            ORDER BY created_at DESC
            LIMIT $1
            """,
            int(limit),
        )
        return {str(r["url_hash"]) for r in rows if r["url_hash"]}

    async def save_fl_seen_hashes(
        self,
        hashes: Set[str],
        max_keep: int = 5000,
        sources_by_hash: Optional[Dict[str, str]] = None,
    ) -> None:
        cleaned = [str(h) for h in hashes if h]
        if not cleaned:
            return
        src_map = sources_by_hash or {}
        sources = [str(src_map.get(h) or "unknown")[:120] for h in cleaned]
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO fl_seen_hashes (url_hash, source)
                SELECT u, s FROM unnest($1::text[], $2::text[]) AS t(u, s)
                ON CONFLICT (url_hash) DO UPDATE SET
                    source = CASE
                        WHEN (fl_seen_hashes.source IS NULL OR fl_seen_hashes.source = 'unknown')
                             AND EXCLUDED.source <> 'unknown'
                        THEN EXCLUDED.source
                        ELSE fl_seen_hashes.source
                    END
                """,
                cleaned,
                sources,
            )
            await conn.execute(
                """
                DELETE FROM fl_seen_hashes
                WHERE url_hash NOT IN (
                    SELECT url_hash FROM fl_seen_hashes
                    ORDER BY created_at DESC
                    LIMIT $1
                )
                """,
                int(max_keep),
            )

    async def load_recent_fl_content_hashes(
        self,
        hours: int = 72,
        limit: int = 5000,
    ) -> Set[str]:
        pool = self._require_pool()
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
        rows = await pool.fetch(
            """
            SELECT content_hash
            FROM fl_seen_content_hashes
            WHERE created_at >= $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            cutoff,
            int(limit),
        )
        return {str(r["content_hash"]) for r in rows if r["content_hash"]}

    async def save_fl_content_hashes(
        self,
        hashes: Set[str],
        sources_by_hash: Optional[Dict[str, str]] = None,
        max_keep_hours: int = 168,
    ) -> None:
        cleaned = [str(h) for h in hashes if h]
        if not cleaned:
            return
        src_map = sources_by_hash or {}
        sources = [str(src_map.get(h) or "unknown")[:120] for h in cleaned]
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(24, int(max_keep_hours)))
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO fl_seen_content_hashes (content_hash, source)
                SELECT c, s FROM unnest($1::text[], $2::text[]) AS t(c, s)
                ON CONFLICT (content_hash) DO UPDATE SET
                    source = CASE
                        WHEN (fl_seen_content_hashes.source IS NULL OR fl_seen_content_hashes.source = 'unknown')
                             AND EXCLUDED.source <> 'unknown'
                        THEN EXCLUDED.source
                        ELSE fl_seen_content_hashes.source
                    END
                """,
                cleaned,
                sources,
            )
            await conn.execute(
                "DELETE FROM fl_seen_content_hashes WHERE created_at < $1",
                cutoff,
            )

    async def count_pending_teasers_by_status(self) -> Dict[str, int]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT status, COUNT(*)::int AS cnt FROM fl_pending_teasers GROUP BY status"
        )
        counts = {"pending": 0, "sent": 0, "failed": 0}
        for r in rows:
            st = str(r["status"] or "").strip().lower()
            if st in counts:
                counts[st] = int(r["cnt"])
        return counts

    async def get_source_analytics_7d(self, days: int = 7) -> Dict[str, Any]:
        pool = self._require_pool()
        period_days = max(1, int(days))
        cutoff = datetime.now(timezone.utc) - timedelta(days=period_days)

        vac_sources = ("habr", "tg", "kadrof", "budu", "hh")
        vac_stats: Dict[str, Dict[str, int]] = {
            src: {"total": 0, "clean": 0, "rejected": 0, "llm_checked": 0, "delivered": 0}
            for src in vac_sources
        }
        fl_seen_by_source: Dict[str, int] = {
            "kwork": 0,
            "reddit": 0,
            "tg_freelance": 0,
            "unknown": 0,
        }

        async with pool.acquire() as conn:
            vac_rows = await conn.fetch(
                """
                SELECT source,
                       COUNT(*)::int AS total,
                       COUNT(*) FILTER (WHERE bait_verdict = 'clean')::int AS clean,
                       COUNT(*) FILTER (WHERE bait_verdict = 'rejected')::int AS rejected,
                       COUNT(*) FILTER (WHERE llm_checked IS TRUE)::int AS llm_checked
                FROM vac_vacancies
                WHERE created_at >= $1
                GROUP BY source
                """,
                cutoff,
            )
            for r in vac_rows:
                src = str(r["source"] or "").strip().lower()
                if src not in vac_stats:
                    vac_stats[src] = {
                        "total": 0,
                        "clean": 0,
                        "rejected": 0,
                        "llm_checked": 0,
                        "delivered": 0,
                    }
                vac_stats[src]["total"] = int(r["total"])
                vac_stats[src]["clean"] = int(r["clean"])
                vac_stats[src]["rejected"] = int(r["rejected"])
                vac_stats[src]["llm_checked"] = int(r["llm_checked"])

            deliv_rows = await conn.fetch(
                """
                SELECT v.source, COUNT(*)::int AS delivered
                FROM vac_deliveries d
                JOIN vac_vacancies v ON v.id = d.vacancy_id
                WHERE d.status = 'sent' AND COALESCE(d.sent_at, d.created_at) >= $1
                GROUP BY v.source
                """,
                cutoff,
            )
            for r in deliv_rows:
                src = str(r["source"] or "").strip().lower()
                if src not in vac_stats:
                    vac_stats[src] = {
                        "total": 0,
                        "clean": 0,
                        "rejected": 0,
                        "llm_checked": 0,
                        "delivered": 0,
                    }
                vac_stats[src]["delivered"] = int(r["delivered"])

            fl_rows = await conn.fetch(
                """
                SELECT COALESCE(NULLIF(source, ''), 'unknown') AS src, COUNT(*)::int AS cnt
                FROM fl_seen_hashes
                WHERE created_at >= $1
                GROUP BY src
                """,
                cutoff,
            )
            for r in fl_rows:
                src = str(r["src"] or "unknown").strip().lower() or "unknown"
                if src.startswith("reddit"):
                    src = "reddit"
                elif src not in fl_seen_by_source:
                    fl_seen_by_source[src] = 0
                fl_seen_by_source[src] = fl_seen_by_source.get(src, 0) + int(r["cnt"])

            ch_row = await conn.fetchrow(
                "SELECT COUNT(*)::int AS cnt FROM fl_seen_content_hashes WHERE created_at >= $1",
                cutoff,
            )
            content_hashes_7d = int(ch_row["cnt"]) if ch_row else 0

        teasers = await self.count_pending_teasers_by_status()
        return {
            "days": period_days,
            "vacancies": vac_stats,
            "freelance": {
                "seen_by_source": fl_seen_by_source,
                "content_hashes_7d": content_hashes_7d,
                "teasers": teasers,
            },
        }

    async def enqueue_pending_teaser(
        self,
        url_hash: str,
        payload_json: str,
        publish_at: datetime,
    ) -> None:
        if not url_hash:
            return
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO fl_pending_teasers (url_hash, payload_json, publish_at, status, attempts)
            VALUES ($1, $2, $3, 'pending', 0)
            ON CONFLICT (url_hash) DO NOTHING
            """,
            str(url_hash),
            str(payload_json),
            _ensure_utc(publish_at),
        )

    async def fetch_due_pending_teasers(
        self,
        now_utc: Optional[datetime] = None,
        limit: int = 20,
    ) -> List[PendingTeaser]:
        pool = self._require_pool()
        cutoff = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        rows = await pool.fetch(
            """
            SELECT id, url_hash, payload_json, publish_at, status, attempts, created_at
            FROM fl_pending_teasers
            WHERE status = 'pending' AND publish_at <= $1
            ORDER BY publish_at ASC, id ASC
            LIMIT $2
            """,
            cutoff,
            int(limit),
        )
        return [
            PendingTeaser(
                id=int(r["id"]),
                url_hash=str(r["url_hash"]),
                payload_json=str(r["payload_json"]),
                publish_at=r["publish_at"],
                status=str(r["status"]),
                attempts=int(r["attempts"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def mark_pending_teaser_sent(self, teaser_id: int) -> None:
        pool = self._require_pool()
        await pool.execute(
            "UPDATE fl_pending_teasers SET status = 'sent' WHERE id = $1",
            int(teaser_id),
        )

    async def mark_pending_teaser_failed(self, teaser_id: int, max_attempts: int = 3) -> int:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            UPDATE fl_pending_teasers
            SET attempts = attempts + 1,
                status = CASE WHEN attempts + 1 >= $2 THEN 'failed' ELSE 'pending' END
            WHERE id = $1
            RETURNING attempts
            """,
            int(teaser_id),
            int(max_attempts),
        )
        return int(row["attempts"]) if row else 0

    async def get_llm_daily_usage(self, day_utc: date) -> int:
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT calls_count FROM llm_daily_usage WHERE day_utc = $1",
            day_utc,
        )
        return int(row["calls_count"]) if row else 0

    async def increment_llm_daily_usage(self, day_utc: date) -> int:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            INSERT INTO llm_daily_usage (day_utc, calls_count)
            VALUES ($1, 1)
            ON CONFLICT (day_utc) DO UPDATE SET
                calls_count = llm_daily_usage.calls_count + 1
            RETURNING calls_count
            """,
            day_utc,
        )
        return int(row["calls_count"]) if row else 1

    async def get_llm_model_daily_usage(self, day_utc: date, model: str) -> int:
        pool = self._require_pool()
        row = await pool.fetchrow(
            "SELECT calls_count FROM llm_model_daily_usage WHERE day_utc = $1 AND model = $2",
            day_utc,
            str(model).strip(),
        )
        return int(row["calls_count"]) if row else 0

    async def increment_llm_model_daily_usage(self, day_utc: date, model: str) -> int:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            INSERT INTO llm_model_daily_usage (day_utc, model, calls_count)
            VALUES ($1, $2, 1)
            ON CONFLICT (day_utc, model) DO UPDATE SET
                calls_count = llm_model_daily_usage.calls_count + 1
            RETURNING calls_count
            """,
            day_utc,
            str(model).strip(),
        )
        return int(row["calls_count"]) if row else 1

    async def record_fl_payment(
        self,
        user_id: int,
        payload: Optional[str],
        amount: int,
        currency: str = "XTR",
        status: str = "completed",
    ) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO fl_payments (user_id, payload, amount, currency, status)
            VALUES ($1, $2, $3, $4, $5)
            """,
            int(user_id),
            str(payload) if payload is not None else None,
            int(amount),
            str(currency or "XTR"),
            str(status or "completed"),
        )

    async def activate_vacancy_pro_plan(
        self,
        telegram_id: int,
        days: int,
        payment_payload: str,
        amount_xtr: int,
    ) -> Optional[VacUser]:
        pool = self._require_pool()
        safe_days = max(1, int(days))
        row = await pool.fetchrow(
            """
            INSERT INTO vac_users (telegram_id, role, access_status, is_active, plan, plan_expires_at)
            VALUES ($1, 'user', 'approved', TRUE, 'pro', NOW() + make_interval(days => $2))
            ON CONFLICT (telegram_id) DO UPDATE SET
                access_status = CASE
                    WHEN vac_users.access_status = 'banned' THEN vac_users.access_status
                    ELSE 'approved'
                END,
                plan = 'pro',
                plan_expires_at = GREATEST(NOW(), COALESCE(vac_users.plan_expires_at, NOW())) + make_interval(days => $2)
            RETURNING *
            """,
            int(telegram_id),
            safe_days,
        )
        await self.record_fl_payment(
            user_id=int(telegram_id),
            payload=payment_payload,
            amount=int(amount_xtr),
            currency="XTR",
            status="completed",
        )
        return self._row_to_user(row) if row else None

    async def expire_overdue_pro_plans(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int:
        pool = self._require_pool()
        cutoff = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        rows = await pool.fetch(
            """
            UPDATE vac_users
            SET plan = 'free'
            WHERE plan = 'pro'
              AND plan_expires_at IS NOT NULL
              AND plan_expires_at <= $1
            RETURNING telegram_id
            """,
            cutoff,
        )
        return len(rows)

    async def count_active_pro_users(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int:
        pool = self._require_pool()
        cutoff = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        val = await pool.fetchval(
            """
            SELECT COUNT(*)
            FROM vac_users
            WHERE plan = 'pro'
              AND (plan_expires_at IS NULL OR plan_expires_at > $1)
            """,
            cutoff,
        )
        return int(val or 0)

    async def count_user_sent_deliveries_today(
        self,
        user_id: int,
        now_utc: Optional[datetime] = None,
    ) -> int:
        pool = self._require_pool()
        ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        day_start = ref.replace(hour=0, minute=0, second=0, microsecond=0)
        val = await pool.fetchval(
            """
            SELECT COUNT(*)
            FROM vac_deliveries
            WHERE user_id = $1
              AND status = 'sent'
              AND sent_at IS NOT NULL
              AND sent_at >= $2
            """,
            int(user_id),
            day_start,
        )
        return int(val or 0)


class InMemoryVacancyStorage:
    """In-memory implementation of VacancyStorage for fast, isolated unit tests."""

    def __init__(self) -> None:
        self._settings: Dict[str, str] = {"registration_mode": "invite_only"}
        self._users: Dict[int, VacUser] = {}
        self._invites: Dict[str, Dict[str, Any]] = {}
        self._preapproved_usernames: Dict[str, Dict[str, Any]] = {}
        self._filters: Dict[int, VacUserFilter] = {}
        self._next_filter_id: int = 1
        self._vacancies: Dict[Tuple[str, str], Tuple[NormalizedVacancy, datetime]] = {}
        self._vacancies_by_id: Dict[int, Tuple[NormalizedVacancy, datetime]] = {}
        self._vacancy_id_by_key: Dict[Tuple[str, str], int] = {}
        self._next_vacancy_id: int = 1
        self._deliveries: Dict[int, Dict[str, Any]] = {}
        self._delivery_keys: Set[Tuple[int, int]] = set()
        self._next_delivery_id: int = 1
        self._blocklist: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._fl_seen_hashes: Dict[str, datetime] = {}
        self._fl_seen_content_hashes: Dict[str, datetime] = {}
        self._fl_seen_content_sources: Dict[str, str] = {}
        self._fl_seen_sources: Dict[str, str] = {}
        self._pending_teasers: List[PendingTeaser] = []
        self._next_teaser_id: int = 1
        self._llm_daily_usage: Dict[date, int] = {}
        self._llm_model_daily_usage: Dict[Tuple[date, str], int] = {}
        self._fl_payments: List[Dict[str, Any]] = []

    async def init(self) -> None:
        self._settings.setdefault("registration_mode", "invite_only")

    async def close(self) -> None:
        return None

    async def get_setting(self, key: str, default: str = "") -> str:
        return self._settings.get(key, default)

    async def set_setting(self, key: str, value: str) -> None:
        self._settings[key] = value

    async def get_user(self, telegram_id: int) -> Optional[VacUser]:
        return self._users.get(telegram_id)

    async def get_user_by_username(self, username: str) -> Optional[VacUser]:
        norm = normalize_username(username)
        if not norm:
            return None
        for user in self._users.values():
            if user.username and user.username.lower() == norm:
                return user
        return None

    async def upsert_user(
        self,
        telegram_id: int,
        username: Optional[str] = None,
        full_name: Optional[str] = None,
        role: str = "user",
        access_status: str = "pending",
    ) -> VacUser:
        norm_username = normalize_username(username)
        existing = self._users.get(telegram_id)
        if existing is not None:
            if norm_username is not None:
                existing.username = norm_username
            if full_name is not None:
                existing.full_name = full_name
            existing.role = role
            existing.access_status = access_status
            return existing

        user = VacUser(
            telegram_id=telegram_id,
            username=norm_username,
            full_name=full_name,
            role=role,
            access_status=access_status,
        )
        self._users[telegram_id] = user
        return user

    async def set_user_access(
        self,
        telegram_id: int,
        access_status: str,
        role: Optional[str] = None,
    ) -> Optional[VacUser]:
        user = self._users.get(telegram_id)
        if user is None:
            return None
        user.access_status = access_status
        if role is not None:
            user.role = role
        return user

    async def mark_admin_notified(self, telegram_id: int) -> None:
        user = self._users.get(telegram_id)
        if user is not None:
            user.admin_notified = True

    async def list_users(self, limit: int = 20) -> List[VacUser]:
        users = sorted(self._users.values(), key=lambda u: u.created_at, reverse=True)
        return users[:limit]

    async def count_users_by_status(self) -> Dict[str, int]:
        counts = {"approved": 0, "pending": 0, "banned": 0}
        for user in self._users.values():
            counts[user.access_status] = counts.get(user.access_status, 0) + 1
        return counts

    async def add_invite(self, username: str, granted_by: int) -> str:
        norm = normalize_username(username)
        if not norm:
            raise ValueError("Username cannot be empty")
        self._invites[norm] = {
            "username": norm,
            "granted_by": granted_by,
            "created_at": datetime.now(timezone.utc),
        }
        return norm

    async def consume_invite(self, username: str) -> bool:
        norm = normalize_username(username)
        if not norm:
            return False
        return self._invites.pop(norm, None) is not None

    async def delete_invite(self, username: str) -> bool:
        return await self.consume_invite(username)

    async def list_invites(self) -> List[Dict[str, Any]]:
        return sorted(self._invites.values(), key=lambda i: i["created_at"], reverse=True)

    async def add_preapproved_username(self, username: str, added_by: int) -> str:
        norm = normalize_username(username)
        if not norm:
            raise ValueError("Username cannot be empty")
        self._preapproved_usernames[norm] = {
            "username": norm,
            "added_by": int(added_by),
            "created_at": datetime.now(timezone.utc),
        }
        return norm

    async def remove_preapproved_username(self, username: str) -> bool:
        norm = normalize_username(username)
        if not norm:
            return False
        return self._preapproved_usernames.pop(norm, None) is not None

    async def is_preapproved_username(self, username: str) -> bool:
        norm = normalize_username(username)
        if not norm:
            return False
        return norm in self._preapproved_usernames

    async def list_preapproved_usernames(self) -> List[str]:
        items = sorted(
            self._preapproved_usernames.values(),
            key=lambda i: i["created_at"],
            reverse=True,
        )
        return [str(i["username"]) for i in items]

    async def ensure_default_filter(self, user_id: int) -> VacUserFilter:
        existing = self._filters.get(user_id)
        if existing is not None:
            return existing
        user_filter = VacUserFilter(id=self._next_filter_id, user_id=user_id)
        self._next_filter_id += 1
        self._filters[user_id] = user_filter
        return user_filter

    async def get_user_filter(self, user_id: int) -> Optional[VacUserFilter]:
        return self._filters.get(user_id)

    async def get_known_external_ids(self, source: str, external_ids: List[str]) -> Set[str]:
        if not external_ids:
            return set()
        wanted = set(external_ids)
        return {
            ext_id
            for (src, ext_id) in self._vacancies.keys()
            if src == source and ext_id in wanted
        }

    async def get_blocked_employer_ids(self) -> Set[str]:
        return {
            pattern
            for (rule_type, pattern) in self._blocklist.keys()
            if rule_type == "employer_id" and pattern
        }

    async def add_blocklist_rule(
        self,
        rule_type: str,
        pattern: str,
        reason: str = "",
        added_by: Optional[int] = None,
    ) -> None:
        key = (rule_type.strip(), pattern.strip())
        self._blocklist[key] = {
            "rule_type": key[0],
            "pattern": key[1],
            "reason": reason,
            "added_by": added_by,
            "created_at": datetime.now(timezone.utc),
        }

    async def list_blocklist_rules(
        self,
        rule_type: Optional[str] = None,
    ) -> List[BlocklistRule]:
        wanted_type = rule_type.strip() if rule_type else None
        items = [
            entry
            for entry in self._blocklist.values()
            if wanted_type is None or entry["rule_type"] == wanted_type
        ]
        items.sort(key=lambda e: e["created_at"], reverse=True)
        return [
            BlocklistRule(
                rule_type=str(e["rule_type"]),
                pattern=str(e["pattern"]),
                reason=str(e.get("reason") or ""),
                added_by=e.get("added_by"),
            )
            for e in items
        ]

    async def remove_blocklist_rule(self, rule_type: str, pattern: str) -> bool:
        key = (rule_type.strip(), pattern.strip())
        return self._blocklist.pop(key, None) is not None

    async def save_vacancies(self, vacancies: List[NormalizedVacancy]) -> int:
        saved = await self.save_vacancies_returning(vacancies)
        return len(saved)

    async def save_vacancies_returning(
        self,
        vacancies: List[NormalizedVacancy],
    ) -> List[Tuple[int, NormalizedVacancy]]:
        saved: List[Tuple[int, NormalizedVacancy]] = []
        now = datetime.now(timezone.utc)
        for v in vacancies:
            key = (v.source, v.external_id)
            if key in self._vacancies:
                continue
            vac_id = self._next_vacancy_id
            self._next_vacancy_id += 1
            self._vacancies[key] = (v, now)
            self._vacancies_by_id[vac_id] = (v, now)
            self._vacancy_id_by_key[key] = vac_id
            saved.append((vac_id, v))
        return saved

    async def exists_content_hash(self, content_hash: str, hours: int = 72) -> bool:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        for v, created_at in self._vacancies.values():
            if v.content_hash == content_hash and created_at >= cutoff:
                return True
        return False

    async def get_existing_content_hashes(
        self,
        content_hashes: List[str],
        hours: int = 72,
    ) -> Set[str]:
        wanted = {h for h in content_hashes if h}
        if not wanted:
            return set()
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        return {
            v.content_hash
            for v, created_at in self._vacancies.values()
            if v.content_hash in wanted and created_at >= cutoff
        }

    async def count_recent_by_employer(self, employer_id: str, hours: int = 48) -> int:
        if not employer_id:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        return sum(
            1
            for v, created_at in self._vacancies.values()
            if v.employer_id == employer_id and created_at >= cutoff
        )

    async def count_recent_by_employers(
        self,
        employer_ids: List[str],
        hours: int = 48,
    ) -> Dict[str, int]:
        wanted = {eid for eid in employer_ids if eid}
        if not wanted:
            return {}
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        counts: Dict[str, int] = {}
        for v, created_at in self._vacancies.values():
            if v.employer_id in wanted and created_at >= cutoff:
                counts[v.employer_id] = counts.get(v.employer_id, 0) + 1
        return counts

    async def list_recent_vacancies(
        self,
        limit: int = 10,
        source: Optional[str] = None,
    ) -> List[NormalizedVacancy]:
        items = [
            (created_at, vac_id, v)
            for vac_id, (v, created_at) in self._vacancies_by_id.items()
            if source is None or v.source == source
        ]
        items.sort(key=lambda triple: (triple[0], triple[1]), reverse=True)
        return [v for _, _, v in items[:limit]]

    async def list_recent_external_ids(
        self,
        source: str,
        limit: int = 500,
    ) -> Set[str]:
        items = [
            (created_at, vac_id, v.external_id)
            for vac_id, (v, created_at) in self._vacancies_by_id.items()
            if v.source == source
        ]
        items.sort(key=lambda triple: (triple[0], triple[1]), reverse=True)
        return {ext_id for _, _, ext_id in items[:limit] if ext_id}

    async def update_user_filter(self, user_id: int, **fields: Any) -> VacUserFilter:
        user_filter = await self.ensure_default_filter(user_id)
        for key, val in fields.items():
            if key not in _ALLOWED_FILTER_FIELDS:
                continue
            if key in ("categories", "include_keywords", "exclude_keywords"):
                val = list(val or [])
            setattr(user_filter, key, val)
        user_filter.updated_at = datetime.now(timezone.utc)
        return user_filter

    async def update_user_settings(
        self,
        telegram_id: int,
        *,
        is_active: Optional[bool] = None,
        tz_offset_hours: Optional[int] = None,
        quiet_start_hour: Any = _UNSET,
        quiet_end_hour: Any = _UNSET,
        digest_enabled: Optional[bool] = None,
    ) -> Optional[VacUser]:
        user = self._users.get(telegram_id)
        if user is None:
            return None
        if is_active is not None:
            user.is_active = bool(is_active)
        if tz_offset_hours is not None:
            user.tz_offset_hours = int(tz_offset_hours)
        if quiet_start_hour is not _UNSET:
            user.quiet_start_hour = None if quiet_start_hour is None else int(quiet_start_hour)
        if quiet_end_hour is not _UNSET:
            user.quiet_end_hour = None if quiet_end_hour is None else int(quiet_end_hour)
        if digest_enabled is not None:
            user.digest_enabled = bool(digest_enabled)
        return user

    async def list_active_approved_users_with_filters(self) -> List[Tuple[VacUser, VacUserFilter]]:
        result: List[Tuple[VacUser, VacUserFilter]] = []
        for user in sorted(self._users.values(), key=lambda u: u.telegram_id):
            if user.access_status == "approved" and user.is_active:
                user_filter = await self.ensure_default_filter(user.telegram_id)
                result.append((user, user_filter))
        return result

    async def get_vacancy_by_id(self, vacancy_id: int) -> Optional[NormalizedVacancy]:
        entry = self._vacancies_by_id.get(vacancy_id)
        return entry[0] if entry else None

    async def enqueue_deliveries(self, pairs: List[Tuple[int, int]]) -> int:
        enqueued = 0
        now = datetime.now(timezone.utc)
        for user_id, vacancy_id in pairs:
            key = (int(user_id), int(vacancy_id))
            if key in self._delivery_keys:
                continue
            delivery_id = self._next_delivery_id
            self._next_delivery_id += 1
            self._delivery_keys.add(key)
            self._deliveries[delivery_id] = {
                "id": delivery_id,
                "user_id": key[0],
                "vacancy_id": key[1],
                "status": "pending",
                "error_text": None,
                "user_feedback": None,
                "created_at": now,
                "sent_at": None,
            }
            enqueued += 1
        return enqueued

    def _build_inmemory_pending_delivery(self, record: Dict[str, Any]) -> Optional[PendingDelivery]:
        user = self._users.get(record["user_id"])
        vac_entry = self._vacancies_by_id.get(record["vacancy_id"])
        if user is None or vac_entry is None:
            return None
        return PendingDelivery(
            delivery_id=int(record["id"]),
            user_id=int(record["user_id"]),
            vacancy_id=int(record["vacancy_id"]),
            tz_offset_hours=int(user.tz_offset_hours),
            quiet_start_hour=user.quiet_start_hour,
            quiet_end_hour=user.quiet_end_hour,
            vacancy=vac_entry[0],
            user_plan=str(user.plan or "free"),
            user_plan_expires_at=user.plan_expires_at,
            user_role=str(user.role or "user"),
            user_username=user.username,
            user_last_limit_notice_day=user.last_limit_notice_day,
        )

    async def fetch_pending_deliveries(self, limit: int = 50) -> List[PendingDelivery]:
        pending_records = [
            rec
            for rec in self._deliveries.values()
            if rec["status"] == "pending"
        ]
        pending_records.sort(key=lambda r: (r["created_at"], r["id"]))
        result: List[PendingDelivery] = []
        for rec in pending_records:
            user = self._users.get(rec["user_id"])
            if user is None or user.access_status != "approved" or not user.is_active:
                continue
            item = self._build_inmemory_pending_delivery(rec)
            if item is not None:
                result.append(item)
                if len(result) >= limit:
                    break
        return result

    async def mark_delivery_sent(self, delivery_id: int) -> None:
        rec = self._deliveries.get(delivery_id)
        if rec is not None:
            rec["status"] = "sent"
            rec["sent_at"] = datetime.now(timezone.utc)
            rec["error_text"] = None

    async def mark_delivery_failed(self, delivery_id: int, error_text: str) -> None:
        rec = self._deliveries.get(delivery_id)
        if rec is not None:
            rec["status"] = "failed"
            rec["error_text"] = (error_text or "")[:500]

    async def mark_delivery_skipped_limit(self, delivery_id: int) -> None:
        rec = self._deliveries.get(delivery_id)
        if rec is not None:
            rec["status"] = "skipped_limit"
            rec["error_text"] = None

    async def mark_user_limit_notice_day(self, telegram_id: int, day_utc: date) -> None:
        user = self._users.get(int(telegram_id))
        if user is not None:
            user.last_limit_notice_day = day_utc

    async def mark_user_digest_day(self, telegram_id: int, day_utc: date) -> None:
        user = self._users.get(int(telegram_id))
        if user is not None:
            user.last_digest_day = day_utc

    async def list_recent_verified_clean_vacancies(
        self,
        hours: int = 24,
        limit: int = 100,
        now_utc: Optional[datetime] = None,
    ) -> List[NormalizedVacancy]:
        ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        cutoff = ref - timedelta(hours=max(1, int(hours)))
        items: List[Tuple[int, datetime, NormalizedVacancy]] = []
        for vac, created_at in self._vacancies_by_id.values():
            created_utc = _ensure_utc(created_at) or ref
            if vac.bait_verdict == "clean" and vac.llm_checked and created_utc >= cutoff:
                items.append((int(vac.quality_score or 0), created_utc, vac))
        items.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [t[2] for t in items[: max(1, int(limit))]]

    async def set_delivery_feedback(
        self,
        delivery_id: int,
        user_id: int,
        feedback: str,
    ) -> Optional[PendingDelivery]:
        rec = self._deliveries.get(delivery_id)
        if rec is None or rec["user_id"] != user_id:
            return None
        rec["user_feedback"] = feedback
        return self._build_inmemory_pending_delivery(rec)

    async def cleanup_old_vacancies(self, retention_days: int = 30) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(retention_days))
        expired_ids: List[int] = []
        for vac_id, (vac, created_at) in list(self._vacancies_by_id.items()):
            if created_at < cutoff:
                expired_ids.append(vac_id)
                self._vacancies_by_id.pop(vac_id, None)
                key = (vac.source, vac.external_id)
                self._vacancies.pop(key, None)
                self._vacancy_id_by_key.pop(key, None)
        if expired_ids:
            expired_set = set(expired_ids)
            for did, rec in list(self._deliveries.items()):
                if rec["vacancy_id"] in expired_set:
                    self._deliveries.pop(did, None)
                    self._delivery_keys.discard((rec["user_id"], rec["vacancy_id"]))
        return len(expired_ids)

    async def purge_vacancies(self) -> int:
        deleted = len(self._vacancies_by_id)
        self._vacancies.clear()
        self._vacancies_by_id.clear()
        self._vacancy_id_by_key.clear()
        self._deliveries.clear()
        self._delivery_keys.clear()
        return deleted

    async def load_fl_seen_hashes(self, limit: int = 5000) -> Set[str]:
        items = sorted(self._fl_seen_hashes.items(), key=lambda kv: kv[1], reverse=True)
        return {h for h, _ in items[: int(limit)]}

    async def save_fl_seen_hashes(
        self,
        hashes: Set[str],
        max_keep: int = 5000,
        sources_by_hash: Optional[Dict[str, str]] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        src_map = sources_by_hash or {}
        for h in hashes:
            if not h:
                continue
            key = str(h)
            if key not in self._fl_seen_hashes:
                self._fl_seen_hashes[key] = now
            new_src = str(src_map.get(key) or "unknown")[:120]
            if key not in self._fl_seen_sources or (
                self._fl_seen_sources[key] == "unknown" and new_src != "unknown"
            ):
                self._fl_seen_sources[key] = new_src
        if len(self._fl_seen_hashes) > int(max_keep):
            items = sorted(self._fl_seen_hashes.items(), key=lambda kv: kv[1], reverse=True)
            kept = dict(items[: int(max_keep)])
            self._fl_seen_hashes = kept
            self._fl_seen_sources = {k: v for k, v in self._fl_seen_sources.items() if k in kept}

    async def load_recent_fl_content_hashes(
        self,
        hours: int = 72,
        limit: int = 5000,
    ) -> Set[str]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
        items = [
            (h, ts)
            for h, ts in self._fl_seen_content_hashes.items()
            if ts >= cutoff
        ]
        items.sort(key=lambda kv: kv[1], reverse=True)
        return {h for h, _ in items[: int(limit)]}

    async def save_fl_content_hashes(
        self,
        hashes: Set[str],
        sources_by_hash: Optional[Dict[str, str]] = None,
        max_keep_hours: int = 168,
    ) -> None:
        now = datetime.now(timezone.utc)
        src_map = sources_by_hash or {}
        for h in hashes:
            if not h:
                continue
            key = str(h)
            if key not in self._fl_seen_content_hashes:
                self._fl_seen_content_hashes[key] = now
            new_src = str(src_map.get(key) or "unknown")[:120]
            if key not in self._fl_seen_content_sources or (
                self._fl_seen_content_sources[key] == "unknown" and new_src != "unknown"
            ):
                self._fl_seen_content_sources[key] = new_src
        cutoff = now - timedelta(hours=max(24, int(max_keep_hours)))
        expired = [k for k, ts in self._fl_seen_content_hashes.items() if ts < cutoff]
        for k in expired:
            self._fl_seen_content_hashes.pop(k, None)
            self._fl_seen_content_sources.pop(k, None)

    async def count_pending_teasers_by_status(self) -> Dict[str, int]:
        counts = {"pending": 0, "sent": 0, "failed": 0}
        for t in self._pending_teasers:
            st = str(t.status or "").strip().lower()
            if st in counts:
                counts[st] += 1
        return counts

    async def get_source_analytics_7d(self, days: int = 7) -> Dict[str, Any]:
        period_days = max(1, int(days))
        cutoff = datetime.now(timezone.utc) - timedelta(days=period_days)

        vac_sources = ("habr", "tg", "kadrof", "budu", "hh")
        vac_stats: Dict[str, Dict[str, int]] = {
            src: {"total": 0, "clean": 0, "rejected": 0, "llm_checked": 0, "delivered": 0}
            for src in vac_sources
        }
        for v, created_at in self._vacancies.values():
            if created_at < cutoff:
                continue
            src = str(v.source or "").strip().lower()
            if src not in vac_stats:
                vac_stats[src] = {
                    "total": 0,
                    "clean": 0,
                    "rejected": 0,
                    "llm_checked": 0,
                    "delivered": 0,
                }
            vac_stats[src]["total"] += 1
            if v.bait_verdict == "clean":
                vac_stats[src]["clean"] += 1
            elif v.bait_verdict == "rejected":
                vac_stats[src]["rejected"] += 1
            if v.llm_checked:
                vac_stats[src]["llm_checked"] += 1

        for rec in self._deliveries.values():
            if rec.get("status") != "sent":
                continue
            ts = rec.get("sent_at") or rec.get("created_at")
            if ts is not None and ts < cutoff:
                continue
            vac_entry = self._vacancies_by_id.get(rec.get("vacancy_id"))
            if not vac_entry:
                continue
            src = str(vac_entry[0].source or "").strip().lower()
            if src not in vac_stats:
                vac_stats[src] = {
                    "total": 0,
                    "clean": 0,
                    "rejected": 0,
                    "llm_checked": 0,
                    "delivered": 0,
                }
            vac_stats[src]["delivered"] += 1

        fl_seen_by_source: Dict[str, int] = {
            "kwork": 0,
            "reddit": 0,
            "tg_freelance": 0,
            "unknown": 0,
        }
        for h, ts in self._fl_seen_hashes.items():
            if ts < cutoff:
                continue
            src = str(self._fl_seen_sources.get(h) or "unknown").strip().lower() or "unknown"
            if src.startswith("reddit"):
                src = "reddit"
            elif src not in fl_seen_by_source:
                fl_seen_by_source[src] = 0
            fl_seen_by_source[src] = fl_seen_by_source.get(src, 0) + 1

        content_hashes_7d = sum(
            1 for ts in self._fl_seen_content_hashes.values() if ts >= cutoff
        )
        teasers = await self.count_pending_teasers_by_status()

        return {
            "days": period_days,
            "vacancies": vac_stats,
            "freelance": {
                "seen_by_source": fl_seen_by_source,
                "content_hashes_7d": content_hashes_7d,
                "teasers": teasers,
            },
        }

    async def enqueue_pending_teaser(
        self,
        url_hash: str,
        payload_json: str,
        publish_at: datetime,
    ) -> None:
        if not url_hash:
            return
        if any(t.url_hash == url_hash for t in self._pending_teasers):
            return
        teaser = PendingTeaser(
            id=self._next_teaser_id,
            url_hash=str(url_hash),
            payload_json=str(payload_json),
            publish_at=_ensure_utc(publish_at) or datetime.now(timezone.utc),
            status="pending",
            attempts=0,
        )
        self._next_teaser_id += 1
        self._pending_teasers.append(teaser)

    async def fetch_due_pending_teasers(
        self,
        now_utc: Optional[datetime] = None,
        limit: int = 20,
    ) -> List[PendingTeaser]:
        cutoff = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        due = [
            t
            for t in self._pending_teasers
            if t.status == "pending" and t.publish_at <= cutoff
        ]
        due.sort(key=lambda t: (t.publish_at, t.id))
        return due[: int(limit)]

    async def mark_pending_teaser_sent(self, teaser_id: int) -> None:
        for t in self._pending_teasers:
            if t.id == int(teaser_id):
                t.status = "sent"
                break

    async def mark_pending_teaser_failed(self, teaser_id: int, max_attempts: int = 3) -> int:
        for t in self._pending_teasers:
            if t.id == int(teaser_id):
                t.attempts += 1
                if t.attempts >= int(max_attempts):
                    t.status = "failed"
                return t.attempts
        return 0

    async def get_llm_daily_usage(self, day_utc: date) -> int:
        return int(self._llm_daily_usage.get(day_utc, 0))

    async def increment_llm_daily_usage(self, day_utc: date) -> int:
        next_val = int(self._llm_daily_usage.get(day_utc, 0)) + 1
        self._llm_daily_usage[day_utc] = next_val
        return next_val

    async def get_llm_model_daily_usage(self, day_utc: date, model: str) -> int:
        return int(self._llm_model_daily_usage.get((day_utc, str(model).strip()), 0))

    async def increment_llm_model_daily_usage(self, day_utc: date, model: str) -> int:
        key = (day_utc, str(model).strip())
        next_val = int(self._llm_model_daily_usage.get(key, 0)) + 1
        self._llm_model_daily_usage[key] = next_val
        return next_val

    async def record_fl_payment(
        self,
        user_id: int,
        payload: Optional[str],
        amount: int,
        currency: str = "XTR",
        status: str = "completed",
    ) -> None:
        self._fl_payments.append(
            {
                "id": len(self._fl_payments) + 1,
                "user_id": int(user_id),
                "payload": str(payload) if payload is not None else None,
                "amount": int(amount),
                "currency": str(currency or "XTR"),
                "status": str(status or "completed"),
                "created_at": datetime.now(timezone.utc),
            }
        )

    async def activate_vacancy_pro_plan(
        self,
        telegram_id: int,
        days: int,
        payment_payload: str,
        amount_xtr: int,
    ) -> Optional[VacUser]:
        uid = int(telegram_id)
        safe_days = max(1, int(days))
        now = datetime.now(timezone.utc)
        user = self._users.get(uid)
        if user is None:
            user = VacUser(
                telegram_id=uid,
                role="user",
                access_status="approved",
                is_active=True,
                plan="pro",
                plan_expires_at=now + timedelta(days=safe_days),
                created_at=now,
            )
            self._users[uid] = user
        else:
            if user.access_status != "banned":
                user.access_status = "approved"
            existing_exp = _ensure_utc(user.plan_expires_at)
            base_dt = existing_exp if (existing_exp is not None and existing_exp > now) else now
            user.plan = "pro"
            user.plan_expires_at = base_dt + timedelta(days=safe_days)

        await self.record_fl_payment(
            user_id=uid,
            payload=payment_payload,
            amount=int(amount_xtr),
            currency="XTR",
            status="completed",
        )
        return user

    async def expire_overdue_pro_plans(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int:
        cutoff = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        expired = 0
        for user in self._users.values():
            if user.plan == "pro" and user.plan_expires_at is not None:
                exp_utc = _ensure_utc(user.plan_expires_at)
                if exp_utc is not None and exp_utc <= cutoff:
                    user.plan = "free"
                    expired += 1
        return expired

    async def count_active_pro_users(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int:
        cutoff = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        count = 0
        for user in self._users.values():
            if user.plan == "pro":
                exp_utc = _ensure_utc(user.plan_expires_at)
                if exp_utc is None or exp_utc > cutoff:
                    count += 1
        return count

    async def count_user_sent_deliveries_today(
        self,
        user_id: int,
        now_utc: Optional[datetime] = None,
    ) -> int:
        uid = int(user_id)
        ref = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        day_start = ref.replace(hour=0, minute=0, second=0, microsecond=0)
        count = 0
        for rec in self._deliveries.values():
            if rec["user_id"] == uid and rec["status"] == "sent":
                sent_at = _ensure_utc(rec.get("sent_at"))
                if sent_at is not None and sent_at >= day_start:
                    count += 1
        return count


_VACANCY_STORAGE: Optional[VacancyStorage] = None


def get_vacancy_storage() -> Optional[VacancyStorage]:
    return _VACANCY_STORAGE


def set_vacancy_storage(storage: Optional[VacancyStorage]) -> None:
    global _VACANCY_STORAGE
    _VACANCY_STORAGE = storage
