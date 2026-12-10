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


def init_db() -> None:
    from . import models  # noqa: F401  (register all models)

    Base.metadata.create_all(bind=get_engine())


def get_db() -> Generator[Session, None, None]:
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()
