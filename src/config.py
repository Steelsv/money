from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional


class Settings(BaseSettings):
    BOT_TOKEN: str = "dummy_token_for_tests"
    BOT_USERNAME: str = "EarnWithAlfaBot"
    PUBLIC_CHANNEL_ID: str = "@your_public_channel"
    VIP_CHANNEL_ID: str = "-1001234567890"
    WEBHOOK_URL: str = "https://lead-radar.onrender.com"
    WEBHOOK_SECRET: str = "change_me_random_string"
    STARS_PRICE_SUB: int = 250
    STARS_PRICE_CSV: int = 100

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
