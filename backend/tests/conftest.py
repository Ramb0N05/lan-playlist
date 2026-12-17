"""Shared pytest fixtures: in-memory SQLite DB, seeded event/config/user."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# pytest-xdist (-n auto): each worker gets its own SQLite file so parallel workers never
# share the CI DATABASE_URL file (a shared file races on table creation -> "table users
# already exists" / readonly-database errors); must run before the app modules read it
_xdist_worker = os.environ.get("PYTEST_XDIST_WORKER")
_db_url = os.environ.get("DATABASE_URL", "")
if _xdist_worker and _db_url.startswith("sqlite:///") and _db_url.endswith(".db"):
    os.environ["DATABASE_URL"] = f"{_db_url[:-3]}-{_xdist_worker}.db"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.db import Base  # noqa: E402
from app.models import ALL_PERMISSIONS, Event, EventConfig, Role, User  # noqa: E402
from app.timeutil import to_iso  # noqa: E402
import json as _json  # noqa: E402


@pytest.fixture(autouse=True)
def _stub_immediate_watchdog_trigger(monkeypatch):
    """S-03: the heartbeat-triggered immediate watchdog tick (MOD-357) must never
    run a real background tick (and thus a real Spotify call) during tests; tests
    that exercise the trigger re-enable it via jobs._watchdog_trigger_enabled."""
    from app.scheduler import jobs

    monkeypatch.setattr(jobs, "_watchdog_trigger_enabled", False)
    # D-453: same for the waveform background fetch triggered by record_play_observation
    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", False)


@pytest.fixture(autouse=True)
def _stub_metrics_record_call(monkeypatch):
    """WP-5: by default the API-call recorder is a no-op so client tests neither
    touch the global DB engine nor write counter rows; WP-5 tests re-enable it."""
    from app.spotify import metrics

    monkeypatch.setattr(metrics, "record_call", lambda family, outcome: None)


@pytest.fixture(autouse=True)
def _reset_sync_rate_limiter():
    """Block 4: the process-wide sliding window of POST /api/admin/playlist/sync
    must not leak between tests."""
    from app.routes import admin_playlist

    admin_playlist._reset_sync_rate_state()
    yield
    admin_playlist._reset_sync_rate_state()


@pytest.fixture(autouse=True)
def _reset_family_rate_limiter():
    """WP-3: the process-wide family rate limiter must not leak between tests."""
    from app.spotify.throttle import family_limiter

    family_limiter.reset()
    yield
    family_limiter.reset()


@pytest.fixture(autouse=True)
def _isolate_quota_cooldowns(monkeypatch):
    """D-450: cooldown persistence must not leak between tests - the process-wide
    in-memory store is reset and persistence is redirected to a throwaway in-memory
    DB (tests that exercise D-450 itself install their own factory via monkeypatch)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401  (register all models)
    from app.db import Base
    from app.spotify import quota

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    monkeypatch.setattr(quota, "_session_factory", sessionmaker(bind=engine))
    quota.cooldowns.reset()
    yield
    quota.cooldowns.reset()


def seed_roles(session):
    session.add(Role(name="admin", display_name="Admin", permissions=_json.dumps(ALL_PERMISSIONS), is_default=0, is_admin_role=1))
    # T2: playlist_manager keeps every previously allowed action (playlist view/edit/
    # shuffle/reorder, budget correction, gaming confirmation)
    session.add(Role(name="playlist_manager", display_name="Playlist-Manager", permissions=_json.dumps({p: True for p in ["playlist.view", "playlist.edit", "playlist.shuffle", "playlist.reorder", "users.budget.correct", "users.gaming.confirm"]}), is_default=0, is_admin_role=0))
    session.add(Role(name="user", display_name="Nutzer", permissions="{}", is_default=1, is_admin_role=0))
    session.commit()


@pytest.fixture()
def db():
    # D-567: StaticPool shares the single in-memory connection across threads, so
    # sync DB work offloaded via run_in_threadpool sees the same database (a default
    # pool would give every thread its own empty :memory: database)
    from sqlalchemy.pool import StaticPool

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    seed_roles(session)
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = User(
        username="alice",
        role="user",
        password_hash="argon2id$dummy",
        login_disabled=0,
        created_at=to_iso(datetime.now(timezone.utc)),
    )
    db.add(u)
    db.commit()
    return u


@pytest.fixture()
def event(db):
    now = datetime.now(timezone.utc)
    e = Event(
        name="LAN Party",
        start_ts=to_iso(now - timedelta(hours=1)),
        end_ts=to_iso(now + timedelta(days=2)),
        latest_add_time=None,
        active_playlist_id="playlist123",
        status="active",
        location_lat=52.52,
        location_lng=13.405,
        timezone="Europe/Berlin",
        created_at=to_iso(now),
    )
    db.add(e)
    db.commit()
    cfg = EventConfig(
        event_id=e.id,
        budget_day1_min=10,
        budget_following_days_min=5,
        max_song_min=8,
        bonus_min_min=2,
        bonus_max_min=5,
        bonus_per_day=1,
        add_after_sunrise=0,
        gaming_required=0,
        budget_reset_mode="additive",
        sunrise_source="sunrise",
    )
    db.add(cfg)
    db.commit()
    return e


class GatedPagesClient:
    """D-529 test helper: serves playlist items in pages; page `gate_after_call`
    blocks on an asyncio.Event so a test can park the sync between page fetches
    (inside the network-await phase)."""

    def __init__(self, items, gate_after_call=2):
        import asyncio

        self._items = items
        self.calls = 0
        self.gate_after_call = gate_after_call
        self.gate = asyncio.Event()

    async def get_playlist_items(self, playlist_id, token, offset=0, limit=100):
        self.calls += 1
        if self.calls == self.gate_after_call:
            await self.gate.wait()
        page = self._items[offset : offset + limit]
        nxt = offset + limit < len(self._items)
        return {"items": page, "total": len(self._items), "limit": limit, "offset": offset, "next": "x" if nxt else None}


@pytest.fixture()
def file_db(tmp_path):
    """File-backed SQLite (WAL) so parallel connections have real lock semantics -
    an in-memory SingletonThreadPool DB would give every thread its own database.
    Yields (session, session_factory, event)."""
    from sqlalchemy import create_engine
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import sessionmaker

    from app.db import Base
    from app.models import Event, EventConfig

    engine = create_engine(
        f"sqlite:///{tmp_path}/locking.db",
        connect_args={"check_same_thread": False, "timeout": 2},
    )

    @sa_event.listens_for(engine, "connect")
    def _wal(dbapi_connection, _record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    now = datetime.now(timezone.utc)
    e = Event(
        name="LAN Party",
        start_ts=to_iso(now - timedelta(hours=1)),
        end_ts=to_iso(now + timedelta(days=2)),
        latest_add_time=None,
        active_playlist_id="playlist123",
        status="active",
        location_lat=52.52,
        location_lng=13.405,
        timezone="Europe/Berlin",
        created_at=to_iso(now),
    )
    session.add(e)
    session.commit()
    session.add(
        EventConfig(
            event_id=e.id,
            budget_day1_min=10,
            budget_following_days_min=5,
            max_song_min=8,
            bonus_min_min=2,
            bonus_max_min=5,
            bonus_per_day=1,
            add_after_sunrise=0,
            gaming_required=0,
            budget_reset_mode="additive",
            sunrise_source="sunrise",
        )
    )
    session.commit()
    yield session, factory, e
    session.close()
