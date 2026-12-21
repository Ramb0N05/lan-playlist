"""ORM models per data model section 18.

Primary keys are autoincrement integers, timestamps are ISO-8601 UTC
strings, booleans are INTEGER 0/1 (NFR-012).
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    REAL,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

ROLE_ADMIN = "admin"
ROLE_PLAYLIST_MANAGER = "playlist_manager"
ROLE_USER = "user"
ROLES = (ROLE_ADMIN, ROLE_PLAYLIST_MANAGER, ROLE_USER)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)
    password_hash: Mapped[str] = mapped_column(String, nullable=False)
    login_disabled: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    theme: Mapped[str] = mapped_column(String, nullable=False, default="theme-dark")  # D-452 + D-622: theme plugin id (theme-light|theme-dark|theme-black)
    features_visible: Mapped[int] = mapped_column(Integer, nullable=False, default=1)  # D-603: feature-group icons on queue/my-songs cards (1|0)
    created_at: Mapped[str] = mapped_column(String, nullable=False)


class Role(Base):
    """Custom roles with display name and granular permission matrix.

    The built-in 'admin' role always has all permissions and cannot be
    deleted; exactly one role is the default role for new users.
    """

    __tablename__ = "roles"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    permissions: Mapped[str] = mapped_column(Text, nullable=False, default="{}")  # JSON map perm -> bool
    is_default: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_admin_role: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


# all permission keys of the granular matrix (T2: one key per protected route,
# missing keys in a stored role JSON count as false)
PERMISSIONS = [
    "events.view",
    "events.manage",
    "users.view",
    "users.edit",
    "users.lock",
    "users.manage",
    "playlist.view",
    "playlist.edit",
    "playlist.sync",  # block 4: dedicated permission for POST /api/admin/playlist/sync
    "playlist.shuffle",
    "playlist.reorder",
    "users.budget.correct",  # E3: renamed from budget.correct
    "users.gaming.confirm",  # E3: renamed from gaming.confirm
    "monitoring.view",
    "monitoring.control",
    "controls.volume",  # volume set operations (public slider, admin volume actions, volume channel) - migrated from monitoring.control
    "stats.view",
    "stats.export",  # default off for custom roles; the admin role gets it automatically via ALL_PERMISSIONS
    "device.manage",
    "spotify.auth",
    "roles.manage",
    "users.lockdown",  # E3: renamed from lockdown
    "logs.audit.view",  # B5: renamed from audit.view; guards GET /api/admin/audit + POST revert
    "logs.backend.view",  # D-106: replaces audit.view on GET /api/admin/logs/backend
    "logs.daemon.view",  # D-106: replaces audit.view on GET /api/admin/logs/daemon
    "plugins.manage",  # PLG-ANF-009: admin tab "Plugins" + /api/admin/plugins routes
]

ALL_PERMISSIONS = {p: True for p in PERMISSIONS}


def display_name_of(user: User) -> str:
    return (user.display_name or "").strip() or user.username


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(String, nullable=False)


class SpotifyAccount(Base):
    __tablename__ = "spotify_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[str | None] = mapped_column(String, nullable=True)
    authorized_at: Mapped[str] = mapped_column(String, nullable=False)
    scopes: Mapped[str] = mapped_column(String, nullable=False)
    spotify_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    spotify_display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    spotify_email: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (CheckConstraint("account IN ('admin','playback')", name="ck_spotify_accounts_account"),)


class PlaybackDevice(Base):
    __tablename__ = "playback_devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    device_token_hash: Mapped[str] = mapped_column(String, nullable=False)
    last_seen: Mapped[str | None] = mapped_column(String, nullable=True)
    spotify_process_status: Mapped[str | None] = mapped_column(String, nullable=True)
    last_report_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    restart_on_exit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    listener_address: Mapped[str | None] = mapped_column(String, nullable=True)
    daemon_version: Mapped[str | None] = mapped_column(String, nullable=True)  # D-500: version of the reporting daemon (heartbeat field daemon_version)
    created_at: Mapped[str] = mapped_column(String, nullable=False)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    start_ts: Mapped[str] = mapped_column(String, nullable=False)
    end_ts: Mapped[str] = mapped_column(String, nullable=False)
    latest_add_time: Mapped[str | None] = mapped_column(String, nullable=True)
    active_playlist_id: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")
    location_lat: Mapped[float] = mapped_column(REAL, nullable=False)
    location_lng: Mapped[float] = mapped_column(REAL, nullable=False)
    timezone: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('active','finished','archived')", name="ck_events_status"),
        Index("ix_events_status", "status"),
    )


class EventConfig(Base):
    __tablename__ = "event_config"

    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), primary_key=True)
    budget_day1_min: Mapped[int] = mapped_column(Integer, nullable=False)
    budget_following_days_min: Mapped[int] = mapped_column(Integer, nullable=False)
    max_song_min: Mapped[int] = mapped_column(Integer, nullable=False)
    bonus_min_min: Mapped[int] = mapped_column(Integer, nullable=False)
    bonus_max_min: Mapped[int] = mapped_column(Integer, nullable=False)
    bonus_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    add_after_sunrise: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    gaming_required: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    budget_reset_mode: Mapped[str] = mapped_column(String, nullable=False, default="additive")
    # block 12: sunrise_source now holds the reset mode (default sunrise); reset_fixed_time
    # is the hh:mm time of the "fixed" mode in the event timezone
    sunrise_source: Mapped[str] = mapped_column(String, nullable=False, default="sunrise")
    reset_fixed_time: Mapped[str | None] = mapped_column(String, nullable=True)
    auto_shuffle: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # MOD-399 (D-089)
    add_mode: Mapped[str] = mapped_column(String, nullable=False, default="standard")  # D-558: song-add position mode (validated app-side, see schemas.ADD_MODES)
    volume_mode: Mapped[str] = mapped_column(String, nullable=False, default="admin")  # volume slider mode on the public page (validated app-side, see services.volume.VOLUME_MODES)

    __table_args__ = (
        CheckConstraint(
            "budget_reset_mode IN ('additive','hard_bonus_lost','hard_bonus_kept')",
            name="ck_event_config_mode",
        ),
        CheckConstraint(
            "sunrise_source IN ('sunrise','fixed','mars','kad_sun','kad_mars')",
            name="ck_event_config_source",
        ),
    )


class EventVolumeSchedule(Base):
    """Volume schedule of one event: points (minute_of_day 0..1439, percent 0..100),
    PK (event_id, minute_of_day). The curve is interpolated linearly with wrap-around
    over midnight (services.volume.resolve_schedule_percent)."""

    __tablename__ = "event_volume_schedule"

    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), primary_key=True)
    minute_of_day: Mapped[int] = mapped_column(Integer, primary_key=True)
    percent: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint("minute_of_day BETWEEN 0 AND 1439", name="ck_evs_minute"),
        CheckConstraint("percent BETWEEN 0 AND 100", name="ck_evs_percent"),
    )


class SunriseTime(Base):
    __tablename__ = "sunrise_times"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), nullable=False)
    day_index: Mapped[int] = mapped_column(Integer, nullable=False)
    sunrise_ts: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint("source IN ('sunrise','fixed','mars','kad_sun','kad_mars')", name="ck_sunrise_source"),
        UniqueConstraint("event_id", "day_index", name="uq_sunrise_event_day"),
    )


class UserEventState(Base):
    __tablename__ = "user_event_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    day_index: Mapped[int] = mapped_column(Integer, nullable=False)
    budget_remaining_sec: Mapped[int] = mapped_column(Integer, nullable=False)
    bonus_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gaming_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bonus_claimed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (UniqueConstraint("event_id", "user_id", "day_index", name="uq_ues_event_user_day"),)


class TrackCache(Base):
    __tablename__ = "track_cache"

    spotify_track_id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    artist: Mapped[str] = mapped_column(String, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    cover_url: Mapped[str | None] = mapped_column(String, nullable=True)
    cover_url_300: Mapped[str | None] = mapped_column(String, nullable=True)  # block 6: ~300px variant for the large covers
    cover_urls: Mapped[str | None] = mapped_column(String, nullable=True)  # D-513: JSON list of all album images [{url, width, height}]
    track_key: Mapped[int | None] = mapped_column(Integer, nullable=True)  # D-515: Spotify key 0-11 (-1 = permanently forbidden 403), from /v1/audio-features
    track_mode: Mapped[int | None] = mapped_column(Integer, nullable=True)  # D-515: 0 = minor, 1 = major
    # D-549: track metrics mirrored from the daemon recording rows (latest merged values)
    median_dbfs: Mapped[float | None] = mapped_column(REAL, nullable=True)
    dynamics_db: Mapped[float | None] = mapped_column(REAL, nullable=True)
    silence_share: Mapped[float | None] = mapped_column(REAL, nullable=True)
    energy_score: Mapped[float | None] = mapped_column(REAL, nullable=True)
    intro_peak_db: Mapped[float | None] = mapped_column(REAL, nullable=True)
    metrics_history: Mapped[str] = mapped_column(Text, nullable=False, default="{}")  # D-549: measurement history JSON for the median merge (pattern of D-535 analysis_history)
    fetched_at: Mapped[str] = mapped_column(String, nullable=False)


class Song(Base):
    __tablename__ = "songs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), nullable=False)
    spotify_track_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    artist: Mapped[str] = mapped_column(String, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    added_by_user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    added_at: Mapped[str] = mapped_column(String, nullable=False)
    position_in_playlist: Mapped[int] = mapped_column(Integer, nullable=False)
    # B4: NULL = active; set when a played song leaves the Spotify playlist (kept as
    # "ENTFERNT" until play-stats clear deletes the row); unplayed songs are deleted hard
    removed_at: Mapped[str | None] = mapped_column(String, nullable=True)


class PlayHistory(Base):
    __tablename__ = "play_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), nullable=False)
    # S1: ON DELETE CASCADE - deleting a Song row cleans its play_history rows
    song_id: Mapped[int] = mapped_column(Integer, ForeignKey("songs.id", ondelete="CASCADE"), nullable=False)
    spotify_track_id: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[str] = mapped_column(String, nullable=False)
    observed_via: Mapped[str] = mapped_column(String, nullable=False)
    # D-457: persisted rating state of this row (NULL=unrated, "partial", "full") so
    # counter transitions apply exactly once, even across restarts
    rating: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (CheckConstraint("observed_via IN ('web_api','daemon')", name="ck_play_history_via"),)


class SongPlayCounter(Base):
    """D-457: persistent per-track play counters (survive play_history cleanup of
    removed songs). PK (event_id, spotify_track_id); last_* hold the last known
    display values so removed tracks still list with title/position."""

    __tablename__ = "song_play_counters"

    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), primary_key=True)
    spotify_track_id: Mapped[str] = mapped_column(String, primary_key=True)
    plays: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    partial_plays: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_title: Mapped[str | None] = mapped_column(String, nullable=True)
    last_artist: Mapped[str | None] = mapped_column(String, nullable=True)
    last_position: Mapped[int | None] = mapped_column(Integer, nullable=True)


class PlayConfirmedSecond(Base):
    """E2: daemon-confirmed seconds of one playback (PlayHistory row).

    second is the 0-based song second (floor(position_ms / 1000) of the daemon
    report); only daemon reports ever confirm seconds, never web_api observations.
    """

    __tablename__ = "play_confirmed_seconds"

    # S1: ON DELETE CASCADE - deleting a PlayHistory row cleans its confirmed seconds
    play_history_id: Mapped[int] = mapped_column(Integer, ForeignKey("play_history.id", ondelete="CASCADE"), primary_key=True)
    second: Mapped[int] = mapped_column(Integer, primary_key=True)


class ApiCallCounter(Base):
    """WP-5 (D-083): per-minute buckets of real Spotify Web API network calls.

    day is YYYY-MM-DD and minute is 0..1439 in the active event's timezone
    (UTC when no active event exists); count is upserted per (day, minute,
    family, outcome). Only real network responses are recorded - requests
    short-circuited by a quota cooldown or the local throttle never land here.
    """

    __tablename__ = "api_call_counters"

    day: Mapped[str] = mapped_column(String, primary_key=True)
    minute: Mapped[int] = mapped_column(Integer, primary_key=True)
    family: Mapped[str] = mapped_column(String, primary_key=True)
    outcome: Mapped[str] = mapped_column(String, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TrackWaveform(Base):
    """D-453: compact per-song waveform - 300 loudness buckets (0..255) as a JSON
    array, min-max normalized per track. status "ok" only when the analysis was
    fetched and bucketed; "failed" locks retries for 24 h (last_attempt_at)."""

    __tablename__ = "track_waveform"

    spotify_track_id: Mapped[str] = mapped_column(String, primary_key=True)
    buckets: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String, nullable=False, default="failed")  # "ok" | "failed"
    last_attempt_at: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)


class TrackWaveformRecording(Base):
    """D-472/D-484: daemon-recorded waveform (loopback RMS), event-scoped.

    seconds = JSON object {"<block_index>": [l, r]} with per-channel RMS 0..1 per
    block of block_ms milliseconds (D-484: 100 ms stereo; legacy rows with
    block_ms = 1000 hold one mono float per second and are upsampled on read).
    Status "growing" while the recording is in progress, finalized to "complete"
    (collected blocks * block_ms cover the full duration) or "partial" on track
    change/stop ("invalidated" via the admin action, D-487). PK (event_id,
    spotify_track_id): recordings are never reused across events; rows of an
    archived event are deleted."""

    __tablename__ = "track_waveform_recording"

    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("events.id"), primary_key=True)
    spotify_track_id: Mapped[str] = mapped_column(String, primary_key=True)
    seconds: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String, nullable=False, default="growing")  # growing|complete|partial|invalidated
    block_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=100)  # D-484; legacy rows migrated with 1000
    recording_plays: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # D-497: finished recording plays
    revalidation_pending: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # D-497: full revalidation still open
    noise_pending_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # D-563: noise-gate discards of the current wave (cap NOISE_PENDING_CAP)
    bpm: Mapped[float | None] = mapped_column(REAL, nullable=True)  # D-499/D-519: tempo of the recording, daemon-reported (None until estimable)
    track_key: Mapped[int | None] = mapped_column(Integer, nullable=True)  # D-519: daemon-reported key 0..11 (C=0), None until estimable
    track_mode: Mapped[int | None] = mapped_column(Integer, nullable=True)  # D-519: daemon-reported mode (1=major, 0=minor)
    analysis_history: Mapped[str] = mapped_column(Text, nullable=False, default="{}")  # D-535: measurement history {"blocks": {"<idx>": [[l,r],...]}, "bpm": [..]} for mean/median merging
    # D-570: per-block song-feature flags JSON {"<idx>": ["zaag", ...]}; NULL = no flag data
    # (rows written by daemons before this feature version - Altrowen marker, they behave
    # unchanged), non-NULL (incl. "{}") = flag data present
    feature_flags: Mapped[str | None] = mapped_column(Text, nullable=True)
    # D-549: track metrics computed exclusively from the raw [l, r] blocks (never from
    # normalized display values); recomputed in full on every merge/finalize/revalidation
    median_dbfs: Mapped[float | None] = mapped_column(REAL, nullable=True)
    dynamics_db: Mapped[float | None] = mapped_column(REAL, nullable=True)
    silence_share: Mapped[float | None] = mapped_column(REAL, nullable=True)
    energy_score: Mapped[float | None] = mapped_column(REAL, nullable=True)
    intro_peak_db: Mapped[float | None] = mapped_column(REAL, nullable=True)  # peak of blocks 0..49 (first 5 s), used by the bossfight add mode
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)


class QuotaCooldown(Base):
    """D-450: persisted QUOTA_EXCEEDED cooldowns (family -> epoch expiry).

    Written fire-and-forget by QuotaCooldownStore.mark() and loaded back into
    the in-memory store at process start, so a cooldown survives a container
    restart and keeps short-circuiting without a network call."""

    __tablename__ = "quota_cooldowns"

    family: Mapped[str] = mapped_column(String, primary_key=True)
    expires_at: Mapped[float] = mapped_column(REAL, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[str] = mapped_column(String, nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    spotify_snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reverted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reverted_by: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    revert_of_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("audit_log.id"), nullable=True)
