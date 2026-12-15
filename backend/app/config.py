"""Environment-based configuration (NFR-007, NFR-011)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    session_secret: str = "dev-only-insecure-secret"
    session_lifetime_sec: int = 12 * 3600  # ANF-122: 12 h
    session_idle_timeout_sec: int = 60 * 60  # ANF-122: 60 min idle
    login_max_failures: int = 5  # ANF-123

    admin_username: str | None = None
    admin_password: str | None = None

    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    spotify_redirect_uri: str = "http://127.0.0.1:8000/callback"
    # comma-separated list of allowed redirect URIs (all must be registered in the
    # Spotify app; LAN-local URIs like http://192.168.1.42:8000/callback enable the
    # direct /callback flow instead of the manual copy-back)
    spotify_redirect_uris: str = ""

    watchdog_interval_sec: int = 60  # NFR-005 (clamped to >= 1s at scheduler setup)
    heartbeat_expected_interval_sec: int = 1  # NFR-006: daemon heartbeats every 1 s

    # WP-3: local per-family rate guard, "family=limit" comma-separated, max calls
    # per 60 s sliding window; families not named (or limit <= 0) are unlimited
    family_rate_limits_per_min: str = "playlists=10"
    # WP-4: per-user search limit per 60 s sliding window (0 disables)
    search_rate_limit_per_user_per_min: int = 15
    # WP-4: server-side cache TTL in seconds for identical search queries (0 disables)
    search_cache_ttl_sec: int = 60

    database_url: str = "sqlite:///./data/app.db"

    # E2: a play counts as fully played when daemon-confirmed seconds cover at
    # least this ratio of the song duration (default 0.98); >= 1 confirmed second
    # below the threshold counts as partially played
    play_confirmed_ratio_threshold: float = 0.98

    # D-470: waveform source - "off" (no waveform at all), "api" (Spotify
    # audio-analysis, D-453; needs a Spotify business account with extended
    # quota, otherwise the endpoint answers 403 permanently) or "daemon"
    # (loopback recording on the playback PC, D-471..D-473). Any other value
    # fails validation and aborts startup.
    waveform_source: Literal["off", "api", "daemon"] = "daemon"  # D-490: daemon loopback is the default source


@lru_cache
def get_settings() -> Settings:
    return Settings()
