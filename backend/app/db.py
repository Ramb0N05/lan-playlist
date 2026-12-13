"""SQLAlchemy setup on SQLite with WAL mode (section 18, NFR-003)."""

from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, event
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
    if settings.database_url.startswith("sqlite"):
        connect_args["timeout"] = 30
    _engine = create_engine(settings.database_url, connect_args=connect_args, future=True)

    @event.listens_for(_engine, "connect")
    def _set_sqlite_wal(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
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
        acc_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(spotify_accounts)"))]
        for col in ("spotify_user_id", "spotify_display_name", "spotify_email"):
            if col not in acc_cols:
                conn.execute(text(f"ALTER TABLE spotify_accounts ADD COLUMN {col} TEXT"))
        # MOD-399 (D-089): auto_shuffle flag on event_config
        cfg_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(event_config)"))]
        if "auto_shuffle" not in cfg_cols:
            conn.execute(text("ALTER TABLE event_config ADD COLUMN auto_shuffle INTEGER NOT NULL DEFAULT 0"))
        sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")).scalar()
        if sql and "ck_users_role" in sql:
            # rebuild users table without the role CHECK constraint
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text(
                "CREATE TABLE users_new (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, "
                "role TEXT NOT NULL, password_hash TEXT NOT NULL, login_disabled INTEGER NOT NULL DEFAULT 0, "
                "display_name TEXT, created_at TEXT NOT NULL)"
            ))
            conn.execute(text(
                "INSERT INTO users_new (id, username, role, password_hash, login_disabled, display_name, created_at) "
                "SELECT id, username, role, password_hash, login_disabled, display_name, created_at FROM users"
            ))
            conn.execute(text("DROP TABLE users"))
            conn.execute(text("ALTER TABLE users_new RENAME TO users"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
        # seed built-in roles
        from .models import ALL_PERMISSIONS
        import json as _json

        builtin = [
            ("admin", "Admin", ALL_PERMISSIONS, 0, 1),
            ("playlist_manager", "Playlist-Manager", {p: True for p in ["playlist.edit", "budget.correct", "gaming.confirm"]}, 0, 0),
            ("user", "Nutzer", {}, 1, 0),
        ]
        for name, dn, perms, is_default, is_admin in builtin:
            exists = conn.execute(text("SELECT name FROM roles WHERE name=:n"), {"n": name}).first()
            if not exists:
                conn.execute(
                    text("INSERT INTO roles (name, display_name, permissions, is_default, is_admin_role) VALUES (:n,:d,:p,:df,:a)"),
                    {"n": name, "d": dn, "p": _json.dumps(perms), "df": is_default, "a": is_admin},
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
