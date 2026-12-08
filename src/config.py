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

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
