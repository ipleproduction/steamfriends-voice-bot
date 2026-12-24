"""Runtime configuration read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta, timezone
from typing import Mapping

# Korea has had no DST since 1988, so a fixed offset is exact and needs no tz database.
KST = timezone(timedelta(hours=9), "KST")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    discord_token: str
    # 0 = setup mode: log the guilds the bot is in and do nothing else.
    guild_id: int
    api_key: str
    db_path: str = "/data/voice.db"
    api_host: str = "0.0.0.0"
    api_port: int = 8080
    # A finished month counts as "complete" when the total unobserved time is at most this.
    complete_max_missing_seconds: int = 3600
    announce_hour_kst: int = 9
    announce_top_n: int = 10
    heartbeat_seconds: int = 60
    # Site-code verification. Both empty = the feature is off.
    site_url: str = ""
    site_bot_key: str = ""

    @property
    def verification_enabled(self) -> bool:
        return bool(self.site_url and self.site_bot_key)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Config":
        def need(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ConfigError(f"{name} is required")
            return value

        def as_int(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be an integer") from exc

        api_key = need("VOICE_STATS_API_KEY")
        if len(api_key) < 32:
            raise ConfigError("VOICE_STATS_API_KEY must be at least 32 characters")

        cfg = cls(
            discord_token=need("DISCORD_TOKEN"),
            guild_id=as_int("GUILD_ID", 0),
            api_key=api_key,
            db_path=env.get("DB_PATH", "").strip() or cls.db_path,
            api_host=env.get("API_HOST", "").strip() or cls.api_host,
            api_port=as_int("API_PORT", cls.api_port),
            complete_max_missing_seconds=as_int(
                "COMPLETE_MAX_MISSING_SECONDS", cls.complete_max_missing_seconds
            ),
            announce_hour_kst=as_int("ANNOUNCE_HOUR_KST", cls.announce_hour_kst),
            announce_top_n=as_int("ANNOUNCE_TOP_N", cls.announce_top_n),
            heartbeat_seconds=as_int("HEARTBEAT_SECONDS", cls.heartbeat_seconds),
            site_url=env.get("SITE_URL", "").strip(),
            site_bot_key=env.get("SITE_BOT_KEY", "").strip(),
        )
        if not 0 <= cfg.announce_hour_kst <= 23:
            raise ConfigError("ANNOUNCE_HOUR_KST must be 0-23")
        if cfg.heartbeat_seconds < 5:
            raise ConfigError("HEARTBEAT_SECONDS must be at least 5")
        if bool(cfg.site_url) != bool(cfg.site_bot_key):
            raise ConfigError("SITE_URL and SITE_BOT_KEY must be set together")
        if cfg.site_url and not cfg.site_url.startswith("https://"):
            raise ConfigError("SITE_URL must start with https://")
        return cfg
