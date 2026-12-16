-- Isolated RU Remote Vacancies module schema (PostgreSQL)
-- All tables use the vac_ prefix to avoid collisions with existing Lead Radar tables.

CREATE TABLE IF NOT EXISTS vac_system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

INSERT INTO vac_system_settings (key, value)
VALUES ('registration_mode', 'invite_only')
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS vac_users (
    telegram_id BIGINT PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    role TEXT NOT NULL DEFAULT 'user',
    access_status TEXT NOT NULL DEFAULT 'pending',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    tz_offset_hours SMALLINT NOT NULL DEFAULT 3,
    quiet_start_hour SMALLINT DEFAULT 23,
    quiet_end_hour SMALLINT DEFAULT 8,
    plan TEXT NOT NULL DEFAULT 'free',
    plan_expires_at TIMESTAMPTZ,
    admin_notified BOOLEAN NOT NULL DEFAULT FALSE,
    last_limit_notice_day DATE,
    digest_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    last_digest_day DATE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vac_access_invites (
    username TEXT PRIMARY KEY,
    granted_by BIGINT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vac_preapproved_usernames (
    username TEXT PRIMARY KEY,
    added_by BIGINT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vac_user_filters (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL UNIQUE REFERENCES vac_users(telegram_id) ON DELETE CASCADE,
    categories TEXT[] NOT NULL DEFAULT ARRAY['support_chat', 'moderator', 'assistant']::TEXT[],
    include_keywords TEXT[] NOT NULL DEFAULT '{}',
    exclude_keywords TEXT[] NOT NULL DEFAULT '{}',
    min_salary_rub INTEGER NOT NULL DEFAULT 0,
    include_no_salary BOOLEAN NOT NULL DEFAULT TRUE,
    strict_remote_only BOOLEAN NOT NULL DEFAULT TRUE,
    no_calls BOOLEAN NOT NULL DEFAULT TRUE,
    no_sales BOOLEAN NOT NULL DEFAULT TRUE,
    no_experience_only BOOLEAN NOT NULL DEFAULT TRUE,
    min_quality_score SMALLINT NOT NULL DEFAULT 35,
    region_note TEXT NOT NULL DEFAULT 'РФ',
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vac_vacancies (
    id BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    employer_id TEXT,
    employer_name TEXT,
    salary_from INTEGER,
    salary_to INTEGER,
    currency TEXT DEFAULT 'RUR',
    city_or_region TEXT,
    url TEXT NOT NULL,
    description_clean TEXT NOT NULL,
    categories TEXT[] NOT NULL DEFAULT '{}',
    work_format_ids TEXT[] NOT NULL DEFAULT '{}',
    has_calls BOOLEAN NOT NULL DEFAULT FALSE,
    has_sales BOOLEAN NOT NULL DEFAULT FALSE,
    is_courier_or_field BOOLEAN NOT NULL DEFAULT FALSE,
    bait_score SMALLINT NOT NULL DEFAULT 0,
    bait_verdict TEXT NOT NULL,
    bait_reasons JSONB NOT NULL DEFAULT '[]',
    llm_checked BOOLEAN NOT NULL DEFAULT FALSE,
    experience_level TEXT NOT NULL DEFAULT 'unknown',
    no_experience_ok BOOLEAN NOT NULL DEFAULT FALSE,
    requires_portfolio BOOLEAN NOT NULL DEFAULT FALSE,
    quality_score SMALLINT NOT NULL DEFAULT 0,
    quality_highlights JSONB NOT NULL DEFAULT '[]',
    summary_clean TEXT NOT NULL DEFAULT '',
    published_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_vac_content_hash
    ON vac_vacancies(content_hash);

CREATE INDEX IF NOT EXISTS idx_vac_employer_recent
    ON vac_vacancies(employer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS vac_deliveries (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES vac_users(telegram_id) ON DELETE CASCADE,
    vacancy_id BIGINT NOT NULL REFERENCES vac_vacancies(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending',
    error_text TEXT,
    user_feedback TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    sent_at TIMESTAMPTZ,
    UNIQUE(user_id, vacancy_id)
);

CREATE INDEX IF NOT EXISTS idx_vac_deliveries_pending
    ON vac_deliveries(status, created_at)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS vac_global_blocklist (
    id SERIAL PRIMARY KEY,
    rule_type TEXT NOT NULL,
    pattern TEXT NOT NULL,
    reason TEXT,
    added_by BIGINT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(rule_type, pattern)
);

-- Idempotent v2.0 schema migrations (preserve existing users, filters, and blocklist)
ALTER TABLE vac_user_filters ADD COLUMN IF NOT EXISTS no_experience_only BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE vac_user_filters ADD COLUMN IF NOT EXISTS min_quality_score SMALLINT NOT NULL DEFAULT 35;

-- Idempotent v2.3/v2.6 default profile migration for newly created filters
ALTER TABLE vac_user_filters ALTER COLUMN categories SET DEFAULT ARRAY['support_chat', 'moderator', 'assistant']::TEXT[];
ALTER TABLE vac_user_filters ALTER COLUMN no_experience_only SET DEFAULT TRUE;
ALTER TABLE vac_user_filters ALTER COLUMN min_quality_score SET DEFAULT 35;

ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS experience_level TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS no_experience_ok BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS requires_portfolio BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS quality_score SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS quality_highlights JSONB NOT NULL DEFAULT '[]';
ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS summary_clean TEXT NOT NULL DEFAULT '';
ALTER TABLE vac_vacancies ADD COLUMN IF NOT EXISTS work_format_ids TEXT[] NOT NULL DEFAULT '{}';

-- Persistent freelance radar seen hashes (survives Render ephemeral disk redeploys)
CREATE TABLE IF NOT EXISTS fl_seen_hashes (
    url_hash TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

ALTER TABLE fl_seen_hashes
    ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'unknown';

-- Persistent freelance radar content-based deduplication (72h window across TG/Kwork/Reddit)
CREATE TABLE IF NOT EXISTS fl_seen_content_hashes (
    content_hash TEXT PRIMARY KEY,
    source TEXT DEFAULT 'unknown',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_fl_seen_content_hashes_created
    ON fl_seen_content_hashes(created_at DESC);

-- Persistent delayed public teasers queue (survives Render restarts/redeploys)
CREATE TABLE IF NOT EXISTS fl_pending_teasers (
    id BIGSERIAL PRIMARY KEY,
    url_hash TEXT UNIQUE NOT NULL,
    payload_json TEXT NOT NULL,
    publish_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_fl_pending_teasers_status_publish
    ON fl_pending_teasers(status, publish_at);

-- Persistent UTC-day LLM call usage counter
CREATE TABLE IF NOT EXISTS llm_daily_usage (
    day_utc DATE PRIMARY KEY,
    calls_count INT NOT NULL DEFAULT 0
);

-- Persistent per-model UTC-day LLM call usage counter
CREATE TABLE IF NOT EXISTS llm_model_daily_usage (
    day_utc DATE NOT NULL,
    model TEXT NOT NULL,
    calls_count INT NOT NULL DEFAULT 0,
    PRIMARY KEY (day_utc, model)
);

-- Persistent Telegram Stars payments log
CREATE TABLE IF NOT EXISTS fl_payments (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    payload TEXT,
    amount INT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'XTR',
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Idempotent v3.2 user columns (limit upsell throttle + daily digest)
ALTER TABLE vac_users ADD COLUMN IF NOT EXISTS last_limit_notice_day DATE;
ALTER TABLE vac_users ADD COLUMN IF NOT EXISTS digest_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE vac_users ADD COLUMN IF NOT EXISTS last_digest_day DATE;
