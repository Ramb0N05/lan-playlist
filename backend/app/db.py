"""SQLAlchemy setup on SQLite with WAL mode (section 18, NFR-003)."""

from __future__ import annotations

import time
from collections.abc import Generator

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal = None


def _make_engine() -> "sessionmaker":
    global _engine, _SessionLocal
    settings = get_settings()
    connect_args = {"check_same_thread": False}
    pool_kwargs: dict = {}
    if settings.database_url.startswith("sqlite"):
        connect_args["timeout"] = 30
        if ":memory:" not in settings.database_url:
            # B11: explicit pool sizing - the default QueuePool (size 5 + overflow 10)
            # was exhausted when the SSE stream held a session for its whole lifetime;
            # in-memory SQLite uses SingletonThreadPool, which rejects pool kwargs
            pool_kwargs = dict(pool_size=10, max_overflow=20, pool_timeout=10, pool_pre_ping=True, pool_recycle=1800)
    _engine = create_engine(settings.database_url, connect_args=connect_args, future=True, **pool_kwargs)

    @event.listens_for(_engine, "connect")
    def _set_sqlite_wal(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        # D-567: per-connection busy timeout - a writer waiting for the SQLite write
        # lock now blocks up to 10 s instead of failing immediately with SQLITE_BUSY
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _SessionLocal


def get_session_factory() -> "sessionmaker":
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = _make_engine()
    return _SessionLocal


def get_engine():
    global _engine
    if _engine is None:
        _make_engine()
    return _engine


def _migrate(engine) -> None:
    """Small SQLite migrations: add users.display_name, drop the fixed role CHECK
    (roles are dynamic via the roles table now), seed built-in roles."""
    from sqlalchemy import text

    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(users)"))]
        if "display_name" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN display_name TEXT"))
        # D-452: per-user theme, default dark
        if "theme" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN theme TEXT NOT NULL DEFAULT 'dark'"))
        # D-603: per-user feature-icon visibility on the queue/my-songs cards, default on
        if "features_visible" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN features_visible INTEGER NOT NULL DEFAULT 1"))
        acc_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(spotify_accounts)"))]
        for col in ("spotify_user_id", "spotify_display_name", "spotify_email"):
            if col not in acc_cols:
                conn.execute(text(f"ALTER TABLE spotify_accounts ADD COLUMN {col} TEXT"))
        # MOD-399 (D-089): auto_shuffle flag on event_config
        cfg_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(event_config)"))]
        if "auto_shuffle" not in cfg_cols:
            conn.execute(text("ALTER TABLE event_config ADD COLUMN auto_shuffle INTEGER NOT NULL DEFAULT 0"))
        # D-558: add_mode on event_config (standard|bossfight|bleifuss|vorbeben|nachbeben|good_night|wake_up)
        if "add_mode" not in cfg_cols:
            conn.execute(text("ALTER TABLE event_config ADD COLUMN add_mode TEXT NOT NULL DEFAULT 'standard'"))
        # volume modes: volume_mode on event_config (everyone|admin|schedule, default admin)
        if "volume_mode" not in cfg_cols:
            conn.execute(text("ALTER TABLE event_config ADD COLUMN volume_mode TEXT NOT NULL DEFAULT 'admin'"))
        # volume modes: per-event volume schedule points (new table, same idempotent pattern as quota_cooldowns)
        if not conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='event_volume_schedule'")).scalar():
            conn.execute(text(
                "CREATE TABLE event_volume_schedule ("
                "event_id INTEGER NOT NULL REFERENCES events(id), minute_of_day INTEGER NOT NULL, percent INTEGER NOT NULL, "
                "PRIMARY KEY (event_id, minute_of_day), "
                "CHECK (minute_of_day BETWEEN 0 AND 1439), CHECK (percent BETWEEN 0 AND 100))"
            ))
        # block 6: ~300px cover variant on track_cache
        tc_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(track_cache)"))]
        if "cover_url_300" not in tc_cols:
            conn.execute(text("ALTER TABLE track_cache ADD COLUMN cover_url_300 TEXT"))
        # D-513: all album images as JSON on track_cache (large-cover selection source)
        if "cover_urls" not in tc_cols:
            conn.execute(text("ALTER TABLE track_cache ADD COLUMN cover_urls TEXT"))
        # D-515: key/mode (tonality) from /v1/audio-features on track_cache
        if "track_key" not in tc_cols:
            conn.execute(text("ALTER TABLE track_cache ADD COLUMN track_key INTEGER"))
        if "track_mode" not in tc_cols:
            conn.execute(text("ALTER TABLE track_cache ADD COLUMN track_mode INTEGER"))
        # D-549: track metrics mirrored from the recording rows + their measurement history
        for col in ("median_dbfs", "dynamics_db", "silence_share", "energy_score", "intro_peak_db"):
            if col not in tc_cols:
                conn.execute(text(f"ALTER TABLE track_cache ADD COLUMN {col} REAL"))
        if "metrics_history" not in tc_cols:
            conn.execute(text("ALTER TABLE track_cache ADD COLUMN metrics_history TEXT NOT NULL DEFAULT '{}'"))
        # D-500: version of the reporting daemon on the device row
        pd_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(playback_devices)"))]
        if "daemon_version" not in pd_cols:
            conn.execute(text("ALTER TABLE playback_devices ADD COLUMN daemon_version TEXT"))
        # D-450: persisted quota cooldowns (new table; create_all covers fresh DBs, this
        # guard covers existing ones - same idempotent pattern as the column adds above)
        if not conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='quota_cooldowns'")).scalar():
            conn.execute(text("CREATE TABLE quota_cooldowns (family TEXT PRIMARY KEY, expires_at REAL NOT NULL)"))
        # D-453: per-song waveform buckets (same idempotent new-table pattern)
        if not conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='track_waveform'")).scalar():
            conn.execute(text(
                "CREATE TABLE track_waveform ("
                "spotify_track_id TEXT PRIMARY KEY, buckets TEXT NOT NULL, "
                "status TEXT NOT NULL, last_attempt_at TEXT, created_at TEXT NOT NULL)"
            ))
        # D-472: daemon-recorded per-second waveforms (same idempotent new-table pattern)
        if not conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='track_waveform_recording'")).scalar():
            conn.execute(text(
                "CREATE TABLE track_waveform_recording ("
                "event_id INTEGER NOT NULL REFERENCES events(id), spotify_track_id TEXT NOT NULL, "
                "seconds TEXT NOT NULL DEFAULT '{}', duration_ms INTEGER NOT NULL DEFAULT 0, "
                "status TEXT NOT NULL DEFAULT 'growing', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY (event_id, spotify_track_id))"
            ))
        # D-484: block grid of the recording (100 ms stereo; existing rows stay legacy
        # 1 s mono via the DEFAULT 1000 and are upsampled on read)
        twr_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(track_waveform_recording)"))]
        if "block_ms" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN block_ms INTEGER NOT NULL DEFAULT 1000"))
        # D-497: multi-pass recording rules (finished plays counter + revalidation flag)
        if "recording_plays" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN recording_plays INTEGER NOT NULL DEFAULT 0"))
        if "revalidation_pending" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN revalidation_pending INTEGER NOT NULL DEFAULT 0"))
        # D-563: noise-gate discard counter of the current wave (R4 cap NOISE_PENDING_CAP)
        if "noise_pending_count" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN noise_pending_count INTEGER NOT NULL DEFAULT 0"))
        # D-499: estimated BPM of the recording
        if "bpm" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN bpm REAL"))
        # D-519: daemon-reported key/mode of the recording (evaluated in the daemon)
        if "track_key" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN track_key INTEGER"))
        if "track_mode" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN track_mode INTEGER"))
        # D-535: measurement history for mean/median merging of revalidated blocks and BPM
        if "analysis_history" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN analysis_history TEXT NOT NULL DEFAULT '{}'"))
        # D-549: track metrics from the raw [l, r] blocks (median/dynamics/silence/energy/intro peak)
        for col in ("median_dbfs", "dynamics_db", "silence_share", "energy_score", "intro_peak_db"):
            if col not in twr_cols:
                conn.execute(text(f"ALTER TABLE track_waveform_recording ADD COLUMN {col} REAL"))
        # D-570: per-block song-feature flags JSON; NULL = no flag data (altrow marker)
        if "feature_flags" not in twr_cols:
            conn.execute(text("ALTER TABLE track_waveform_recording ADD COLUMN feature_flags TEXT"))
        # B4: removed_at on songs (NULL = active; played songs removed from the
        # Spotify playlist are kept as removed until play-stats clear)
        song_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(songs)"))]
        if "removed_at" not in song_cols:
            conn.execute(text("ALTER TABLE songs ADD COLUMN removed_at TEXT"))
        # D-457: persisted rating state per play_history row + persistent play counters
        ph_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(play_history)"))]
        if "rating" not in ph_cols:
            conn.execute(text("ALTER TABLE play_history ADD COLUMN rating TEXT"))
        if not conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='song_play_counters'")).scalar():
            conn.execute(text(
                "CREATE TABLE song_play_counters ("
                "event_id INTEGER NOT NULL REFERENCES events(id), spotify_track_id TEXT NOT NULL, "
                "plays INTEGER NOT NULL DEFAULT 0, partial_plays INTEGER NOT NULL DEFAULT 0, "
                "last_title TEXT, last_artist TEXT, last_position INTEGER, "
                "PRIMARY KEY (event_id, spotify_track_id))"
            ))
        # S1: ON DELETE CASCADE on play_history.song_id and play_confirmed_seconds.play_history_id.
        # Existing DBs get a table rebuild (same pattern as the event_config/users rebuilds below);
        # the rebuild only runs when the FK definition lacks CASCADE, so it is idempotent and
        # fresh DBs (create_all already emits CASCADE from the model) are untouched.
        def _fk_has_cascade(table: str, column: str) -> bool:
            for row in conn.execute(text(f"PRAGMA foreign_key_list({table})")).all():
                if row[3] == column:
                    return str(row[6]).upper() == "CASCADE"
            return False

        ph_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='play_history'")).scalar()
        if ph_sql and not _fk_has_cascade("play_history", "song_id"):
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(
                "CREATE TABLE play_history_new ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "event_id INTEGER NOT NULL REFERENCES events(id), "
                "song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE, "
                "spotify_track_id TEXT NOT NULL, started_at TEXT NOT NULL, observed_via TEXT NOT NULL, "
                "rating TEXT, "
                "CONSTRAINT ck_play_history_via CHECK (observed_via IN ('web_api','daemon')))"
            ))
            conn.execute(text(
                "INSERT INTO play_history_new (id, event_id, song_id, spotify_track_id, started_at, observed_via, rating) "
                "SELECT id, event_id, song_id, spotify_track_id, started_at, observed_via, rating FROM play_history"
            ))
            conn.execute(text("DROP TABLE play_history"))
            conn.execute(text("ALTER TABLE play_history_new RENAME TO play_history"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        pcs_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='play_confirmed_seconds'")).scalar()
        if pcs_sql and not _fk_has_cascade("play_confirmed_seconds", "play_history_id"):
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(
                "CREATE TABLE play_confirmed_seconds_new ("
                "play_history_id INTEGER NOT NULL REFERENCES play_history(id) ON DELETE CASCADE, "
                "second INTEGER NOT NULL, "
                "PRIMARY KEY (play_history_id, second))"
            ))
            conn.execute(text(
                "INSERT INTO play_confirmed_seconds_new (play_history_id, second) "
                "SELECT play_history_id, second FROM play_confirmed_seconds"
            ))
            conn.execute(text("DROP TABLE play_confirmed_seconds"))
            conn.execute(text("ALTER TABLE play_confirmed_seconds_new RENAME TO play_confirmed_seconds"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        # S1: orphaned rows (possible in DBs written before the CASCADE rebuild) are logged,
        # never crash the migration
        fk_violations = conn.execute(text("PRAGMA foreign_key_check")).all()
        if fk_violations:
            import logging

            logging.getLogger("lan-playlist").warning("S1: PRAGMA foreign_key_check reported %d violation(s) after migration: %s", len(fk_violations), fk_violations[:10])
        # block 12: reset modes replace the old sunrise sources; SQLite enforces CHECK
        # constraints on insert, so the constrained tables are rebuilt with data copy
        cfg_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='event_config'")).scalar()
        if cfg_sql and "'kad_sun'" not in cfg_sql and ("ck_event_config_source" in cfg_sql or "'api'" in cfg_sql):
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(
                "CREATE TABLE event_config_new ("
                "event_id INTEGER PRIMARY KEY REFERENCES events(id), "
                "budget_day1_min INTEGER NOT NULL, budget_following_days_min INTEGER NOT NULL, "
                "max_song_min INTEGER NOT NULL, bonus_min_min INTEGER NOT NULL, bonus_max_min INTEGER NOT NULL, "
                "bonus_per_day INTEGER NOT NULL DEFAULT 1, add_after_sunrise INTEGER NOT NULL DEFAULT 1, "
                "gaming_required INTEGER NOT NULL DEFAULT 1, budget_reset_mode TEXT NOT NULL DEFAULT 'additive', "
                "sunrise_source TEXT NOT NULL DEFAULT 'sunrise', reset_fixed_time TEXT, "
                "auto_shuffle INTEGER NOT NULL DEFAULT 0, "
                "CONSTRAINT ck_event_config_mode CHECK (budget_reset_mode IN ('additive','hard_bonus_lost','hard_bonus_kept')), "
                "CONSTRAINT ck_event_config_source CHECK (sunrise_source IN ('sunrise','fixed','mars','kad_sun','kad_mars')))"
            ))
            conn.execute(text(
                "INSERT INTO event_config_new (event_id, budget_day1_min, budget_following_days_min, max_song_min, "
                "bonus_min_min, bonus_max_min, bonus_per_day, add_after_sunrise, gaming_required, budget_reset_mode, "
                "sunrise_source, reset_fixed_time, auto_shuffle) "
                "SELECT event_id, budget_day1_min, budget_following_days_min, max_song_min, "
                "bonus_min_min, bonus_max_min, bonus_per_day, add_after_sunrise, gaming_required, budget_reset_mode, "
                # old sources api/local map to sunrise
                "CASE WHEN sunrise_source IN ('api','local','local_fallback') THEN 'sunrise' ELSE sunrise_source END, "
                "NULL, auto_shuffle FROM event_config"
            ))
            conn.execute(text("DROP TABLE event_config"))
            conn.execute(text("ALTER TABLE event_config_new RENAME TO event_config"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        sun_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='sunrise_times'")).scalar()
        if sun_sql and "'kad_sun'" not in sun_sql and ("ck_sunrise_source" in sun_sql or "'local_fallback'" in sun_sql):
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(
                "CREATE TABLE sunrise_times_new ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL REFERENCES events(id), "
                "day_index INTEGER NOT NULL, sunrise_ts TEXT NOT NULL, source TEXT NOT NULL, "
                "CONSTRAINT ck_sunrise_source CHECK (source IN ('sunrise','fixed','mars','kad_sun','kad_mars')), "
                "CONSTRAINT uq_sunrise_event_day UNIQUE (event_id, day_index))"
            ))
            conn.execute(text(
                "INSERT INTO sunrise_times_new (id, event_id, day_index, sunrise_ts, source) "
                "SELECT id, event_id, day_index, sunrise_ts, "
                "CASE WHEN source IN ('api','local','local_fallback') THEN 'sunrise' ELSE source END "
                "FROM sunrise_times"
            ))
            conn.execute(text("DROP TABLE sunrise_times"))
            conn.execute(text("ALTER TABLE sunrise_times_new RENAME TO sunrise_times"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")).scalar()
        if sql and "ck_users_role" in sql:
            # rebuild users table without the role CHECK constraint
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(
                "CREATE TABLE users_new (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, "
                "role TEXT NOT NULL, password_hash TEXT NOT NULL, login_disabled INTEGER NOT NULL DEFAULT 0, "
                "display_name TEXT, theme TEXT NOT NULL DEFAULT 'theme-dark', created_at TEXT NOT NULL)"
            ))
            conn.execute(text(
                "INSERT INTO users_new (id, username, role, password_hash, login_disabled, display_name, theme, created_at) "
                "SELECT id, username, role, password_hash, login_disabled, display_name, theme, created_at FROM users"
            ))
            conn.execute(text("DROP TABLE users"))
            conn.execute(text("ALTER TABLE users_new RENAME TO users"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        # B5: one-time idempotent migration - audit.view=true in stored role JSONs is
        # carried over to logs.audit.view=true unless that key is already set there
        import json as _json

        for rname, rperms in conn.execute(text("SELECT name, permissions FROM roles")).all():
            try:
                perms = _json.loads(rperms or "{}")
            except Exception:
                continue
            if isinstance(perms, dict) and perms.get("audit.view") and "logs.audit.view" not in perms:
                perms["logs.audit.view"] = True
                conn.execute(text("UPDATE roles SET permissions=:p WHERE name=:n"), {"p": _json.dumps(perms), "n": rname})
        # E3: one-time idempotent renames - old key true -> new key true unless the
        # new key is already set there (same pattern as D-428)
        e3_renames = (
            ("lockdown", "users.lockdown"),
            ("budget.correct", "users.budget.correct"),
            ("gaming.confirm", "users.gaming.confirm"),
        )
        for rname, rperms in conn.execute(text("SELECT name, permissions FROM roles")).all():
            try:
                perms = _json.loads(rperms or "{}")
            except Exception:
                continue
            if not isinstance(perms, dict):
                continue
            changed = False
            for old_key, new_key in e3_renames:
                if perms.get(old_key) and new_key not in perms:
                    perms[new_key] = True
                    changed = True
            if changed:
                conn.execute(text("UPDATE roles SET permissions=:p WHERE name=:n"), {"p": _json.dumps(perms), "n": rname})
        # volume modes: one-time idempotent takeover - every role with
        # monitoring.control=true gets controls.volume=true unless that key is
        # already set, so existing roles with monitoring rights keep the volume
        # control (same pattern as B5/E3 above)
        for rname, rperms in conn.execute(text("SELECT name, permissions FROM roles")).all():
            try:
                perms = _json.loads(rperms or "{}")
            except Exception:
                continue
            if isinstance(perms, dict) and perms.get("monitoring.control") and "controls.volume" not in perms:
                perms["controls.volume"] = True
                conn.execute(text("UPDATE roles SET permissions=:p WHERE name=:n"), {"p": _json.dumps(perms), "n": rname})
        # seed built-in roles
        from .models import ALL_PERMISSIONS

        builtin = [
            ("admin", "Admin", ALL_PERMISSIONS, 0, 1),
            ("playlist_manager", "Playlist-Manager", {p: True for p in ["playlist.edit", "users.budget.correct", "users.gaming.confirm"]}, 0, 0),  # E3: renamed keys
            ("user", "Nutzer", {}, 1, 0),
        ]
        for name, dn, perms, is_default, is_admin in builtin:
            exists = conn.execute(text("SELECT name FROM roles WHERE name=:n"), {"n": name}).first()
            if not exists:
                conn.execute(
                    text("INSERT INTO roles (name, display_name, permissions, is_default, is_admin_role) VALUES (:n,:d,:p,:df,:a)"),
                    {"n": name, "d": dn, "p": _json.dumps(perms), "df": is_default, "a": is_admin},
                )
        # D-622/THEME-2: migrate legacy theme names to theme plugin ids (idempotent -
        # after the first run no row matches the legacy values anymore). Runs last,
        # right before commit: as the first DML in this migration it would open the
        # transaction and make the PRAGMA foreign_keys=OFF of the table rebuilds above
        # a no-op (SQLite ignores that pragma inside an open transaction).
        conn.execute(
            text("UPDATE users SET theme = 'theme-' || theme WHERE theme IN ('light', 'dark', 'black')")
        )
        conn.commit()


def init_db() -> None:
    from . import models  # noqa: F401  (register all models)

    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    _migrate(engine)


def get_db() -> Generator[Session, None, None]:
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()


# D-567: bounded write-transaction helper. SQLITE_BUSY ("database is locked") is not
# retried by busy_timeout when a connection tries to UPGRADE an open read snapshot into
# a write transaction (WAL snapshot semantics) - that upgrade is exactly what made the
# heartbeat fail with a 500 while the watchdog/sync/add_song held the write lock. The
# helper therefore rolls the session back first (no read snapshot survives into the write)
# and opens the transaction explicitly with BEGIN IMMEDIATE, so the write lock is acquired
# up front; a remaining lock conflict is retried a bounded number of times with a short
# backoff before the error is raised.
WRITE_TXN_RETRY_ATTEMPTS = 5
WRITE_TXN_RETRY_BACKOFF_SEC = 0.05


def is_locked_error(exc: Exception) -> bool:
    """D-567: True for SQLITE_BUSY 'database is locked' OperationalErrors."""
    return isinstance(exc, OperationalError) and "database is locked" in str(exc).lower()


def write_txn(session: Session, fn, *, attempts: int = WRITE_TXN_RETRY_ATTEMPTS, backoff: float = WRITE_TXN_RETRY_BACKOFF_SEC):
    """D-567: run fn(session) in one short BEGIN IMMEDIATE write transaction with a
    bounded retry on 'database is locked'. The session is rolled back before BEGIN, so
    a previously opened read snapshot is never upgraded into a write transaction.
    Returns fn's result."""
    for attempt in range(1, attempts + 1):
        try:
            session.rollback()  # end any open read snapshot before taking the write lock
            session.execute(text("BEGIN IMMEDIATE"))
            result = fn(session)
            session.commit()
            return result
        except Exception as exc:
            session.rollback()
            if is_locked_error(exc) and attempt < attempts:
                time.sleep(backoff * attempt)
                continue
            raise
