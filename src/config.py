from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional, Any


class Settings(BaseSettings):
    BOT_TOKEN: str = "dummy_token_for_tests"
    BOT_USERNAME: str = "EarnWithAlfaBot"
    PUBLIC_CHANNEL_ID: str = "@your_public_channel"
    VIP_CHANNEL_ID: str = "-1001234567890"
    ADMIN_LOG_CHAT_ID: Optional[str] = None
    ADMIN_USER_ID: Optional[int] = None
    WEBHOOK_URL: str = "https://lead-radar.onrender.com"
    WEBHOOK_SECRET: str = "change_me_random_string"
    STARS_PRICE_SUB: int = 250
    STARS_PRICE_CSV: int = 100
    ENABLE_TEST_INVOICE: bool = False
    TG_ORDER_CHANNELS: str = "job_python,FreeVacanciesIT"
    ENABLE_BACKGROUND_RADAR: bool = True
    FL_RADAR_INTERVAL_SECONDS: int = 180
    REDDIT_CLIENT_ID: str = ""
    REDDIT_CLIENT_SECRET: str = ""
    REDDIT_USER_AGENT: str = "python:it-lead-radar:v1.2 (by /u/Steelsv)"
    VACANCY_MODULE_ENABLED: bool = False
    DATABASE_URL: Optional[str] = None
    VACANCY_POLL_INTERVAL_SECONDS: int = 900
    HH_USER_AGENT: str = "LeadRadarBot/1.0 (contact@example.com)"
    HH_ACCESS_TOKEN: str = ""
    VACANCY_TG_CHANNELS: str = ""
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = ""
    LLM_MODEL: str = ""
    FL_LLM_MODEL: str = "openai/gpt-oss-20b"
    LLM_MAX_CALLS_PER_DAY: int = 95
    FL_MIN_BUDGET_RUB: int = 1500
    KWORK_CATEGORY_IDS: str = "11,15"
    KADROF_ENABLED: bool = True
    BUDU_ENABLED: bool = True
    CUSTOM_EMOJI_ENABLED: bool = False
    VACANCY_CHANNEL_ID: str = ""
    VACANCY_PRO_PRICE_XTR: int = 100
    VACANCY_PRO_DAYS: int = 30
    VACANCY_FREE_DAILY_LIMIT: int = 2

    @field_validator("ADMIN_USER_ID", mode="before")
    @classmethod
    def parse_admin_id(cls, v: Any) -> Optional[int]:
        if v is None or v == "":
            return None
        return int(v)

    @field_validator("ADMIN_LOG_CHAT_ID", mode="before")
    @classmethod
    def parse_admin_log_chat(cls, v: Any) -> Optional[str]:
        if not v:
            return None
        return str(v)

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def parse_database_url(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip()
        return cleaned if cleaned else None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
