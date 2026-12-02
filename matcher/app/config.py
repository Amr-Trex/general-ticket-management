"""Application configuration loaded from environment variables and .env."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the Pretix payment matcher and Discord bot."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Pretix integration
    PRETIX_BASE_URL: str = ""
    PRETIX_ORGANIZER_SLUG: str = ""
    PRETIX_EVENT_SLUG: str = ""
    PRETIX_API_TOKEN: str = ""
    PRETIX_WEBHOOK_SECRET: str = ""
    TID_QUESTION_IDENTIFIER: str = "PAYMENT_TID"
    SENDER_NAME_QUESTION_IDENTIFIER: str = "SENDER_NAME"

    # Gmail IMAP polling
    GMAIL_USER: str = ""
    GMAIL_APP_PASSWORD: str = ""
    GMAIL_MAILBOX: str = "INBOX"
    GMAIL_POLL_INTERVAL_SECONDS: int = 15
    ALLOWED_BANK_SENDERS: str = ""

    # Discord bot
    DISCORD_BOT_TOKEN: str = ""
    DISCORD_GUILD_ID: int = 0
    DISCORD_PENDING_CHANNEL_ID: int = 0
    DISCORD_VERIFIED_CHANNEL_ID: int | None = None
    DISCORD_BANK_EMAILS_CHANNEL_ID: int | None = None
    DISCORD_ADMIN_ROLE_ID: str | int | None = None
    DISCORD_ADMIN_USER_IDS: str | int | None = ""

    # Storage & matching parameters
    DATABASE_PATH: str = "/app/data/matcher.db"
    MATCH_TIME_WINDOW_MINUTES: int = 30
    FUZZY_NAME_THRESHOLD: float = 0.80
    LOG_LEVEL: str = "INFO"

    @field_validator(
        "DISCORD_VERIFIED_CHANNEL_ID",
        "DISCORD_BANK_EMAILS_CHANNEL_ID",
        "DISCORD_ADMIN_ROLE_ID",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("PRETIX_BASE_URL", mode="after")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("DISCORD_BOT_TOKEN", mode="after")
    @classmethod
    def _clean_discord_token(cls, value: str) -> str:
        cleaned = value.strip().strip('"').strip("'")
        if cleaned.startswith("Bot "):
            cleaned = cleaned[4:].strip()
        return cleaned

    @property
    def verified_channel_id(self) -> int:
        return self.DISCORD_VERIFIED_CHANNEL_ID or self.DISCORD_PENDING_CHANNEL_ID

    @property
    def bank_emails_channel_id(self) -> int:
        return self.DISCORD_BANK_EMAILS_CHANNEL_ID or self.DISCORD_PENDING_CHANNEL_ID

    @property
    def allowed_bank_senders_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.ALLOWED_BANK_SENDERS.split(",")
            if item.strip()
        }

    @staticmethod
    def _parse_id_set(value: str | int | None) -> set[int]:
        if value is None:
            return set()
        if isinstance(value, int):
            return {value}
        ids: set[int] = set()
        for raw in str(value).split(","):
            cleaned = raw.strip()
            if cleaned:
                ids.add(int(cleaned))
        return ids

    @property
    def admin_role_ids_set(self) -> set[int]:
        return self._parse_id_set(self.DISCORD_ADMIN_ROLE_ID)

    @property
    def admin_user_ids_set(self) -> set[int]:
        return self._parse_id_set(self.DISCORD_ADMIN_USER_IDS)

    def validate_runtime(self) -> None:
        """Verify mandatory runtime credentials before starting live workers."""
        required_str = {
            "PRETIX_BASE_URL": self.PRETIX_BASE_URL,
            "PRETIX_ORGANIZER_SLUG": self.PRETIX_ORGANIZER_SLUG,
            "PRETIX_EVENT_SLUG": self.PRETIX_EVENT_SLUG,
            "PRETIX_API_TOKEN": self.PRETIX_API_TOKEN,
            "PRETIX_WEBHOOK_SECRET": self.PRETIX_WEBHOOK_SECRET,
            "GMAIL_USER": self.GMAIL_USER,
            "GMAIL_APP_PASSWORD": self.GMAIL_APP_PASSWORD,
            "DISCORD_BOT_TOKEN": self.DISCORD_BOT_TOKEN,
        }
        missing = [key for key, val in required_str.items() if not val.strip()]
        if self.DISCORD_GUILD_ID <= 0:
            missing.append("DISCORD_GUILD_ID")
        if self.DISCORD_PENDING_CHANNEL_ID <= 0:
            missing.append("DISCORD_PENDING_CHANNEL_ID")
        if not self.admin_role_ids_set and not self.admin_user_ids_set:
            missing.append("DISCORD_ADMIN_ROLE_ID or DISCORD_ADMIN_USER_IDS")

        if missing:
            raise ValueError(
                f"Missing required environment configuration: {', '.join(missing)}"
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
