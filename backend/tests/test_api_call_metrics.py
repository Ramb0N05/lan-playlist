"""WP-5 (D-083): ApiCallCounter recording via metrics.record_call, the
GET /api/admin/stats/api-calls day curve, and api_calls_hour in live stats.

All Spotify traffic is intercepted (httpx.MockTransport or fakes) - S-03.
"""

import os

# per pytest-xdist worker: own /tmp DB files so parallel workers never collide
_XDIST = os.environ.get("PYTEST_XDIST_WORKER", "")
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = f"sqlite:////tmp/lan-playlist-test-{_XDIST}-metrics.db"
import pathlib as _pl

for _suffix in ("", "-wal", "-shm"):
    _p = _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-metrics.db{_suffix}")
    if _p.exists():
        _p.unlink()

import app.spotify.metrics as metrics_mod  # noqa: E402
from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import ApiCallCounter, Event, EventConfig, User  # noqa: E402
from app.services import stats  # noqa: E402
from app.spotify.client import QuotaActiveError, SpotifyClient  # noqa: E402
from app.spotify.quota import cooldowns  # noqa: E402
from app.timeutil import to_iso  # noqa: E402

_real_record_call = metrics_mod.record_call


@pytest.fixture()
def metrics_factory(db, event, monkeypatch):
    """Point metrics.record_call at the in-memory test DB and re-enable the real
    recorder (conftest stubs it globally)."""
    factory = sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("app.db.get_session_factory", lambda: factory)
    monkeypatch.setattr(metrics_mod, "record_call", _real_record_call)
    cooldowns.reset()
    yield db
    cooldowns.reset()


@pytest.fixture()
def file_db(monkeypatch):
    """File-backed DB (the TestClient worker thread cannot see a :memory: DB);
    also used as the metrics session factory so record_call writes here."""
    for suffix in ("", "-wal", "-shm"):
        _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-metrics-api.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:////tmp/lan-playlist-test-{_XDIST}-metrics-api.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    from tests.conftest import seed_roles

    seed_roles(session)
    monkeypatch.setattr("app.db.get_session_factory", lambda: factory)
    monkeypatch.setattr(metrics_mod, "record_call", _real_record_call)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    event = Event(name="Party", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=2)),
                  latest_add_time=None, active_playlist_id="pl1", status="active",
                  location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=to_iso(now))
    session.add(event)
    session.commit()
    session.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
                            bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0, gaming_required=0,
                            budget_reset_mode="additive", sunrise_source="sunrise"))
    session.commit()
    cooldowns.reset()
    yield session
    cooldowns.reset()
    session.close()


def test_record_call_upserts_counter_rows(metrics_factory):
    db = metrics_factory
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    tz = ZoneInfo(event.timezone)
    now = datetime.now(tz)
    day = now.strftime("%Y-%m-%d")
    minute = now.hour * 60 + now.minute
    metrics_mod.record_call("playlists", "ok")
    metrics_mod.record_call("playlists", "ok")
    metrics_mod.record_call("playlists", "rate_limited")
    rows = {(r.family, r.outcome): r for r in db.execute(select(ApiCallCounter)).scalars().all()}
    assert rows[("playlists", "ok")].count == 2
    assert rows[("playlists", "rate_limited")].count == 1
    assert rows[("playlists", "ok")].day == day
    assert rows[("playlists", "ok")].minute == minute


def test_record_call_retries_on_database_locked_then_succeeds(monkeypatch, caplog, metrics_factory):
    """B7: one OperationalError 'database is locked' is retried (50 ms backoff, patched
    out here) and the upsert then succeeds - the row is written and no warning is logged."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    attempts = {"n": 0}
    real_upsert = metrics_mod._upsert_counter

    def flaky(day, minute, family, outcome):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OperationalError("INSERT INTO api_call_counters ...", {}, sqlite3.OperationalError("database is locked"))
        return real_upsert(day, minute, family, outcome)

    monkeypatch.setattr(metrics_mod, "_upsert_counter", flaky)
    monkeypatch.setattr(metrics_mod.time, "sleep", lambda _s: None)
    with caplog.at_level("WARNING"):
        metrics_mod.record_call("playlists", "quota_exceeded")
    assert attempts["n"] == 2
    db = metrics_factory
    rows = db.execute(
        select(ApiCallCounter).where(ApiCallCounter.family == "playlists", ApiCallCounter.outcome == "quota_exceeded")
    ).scalars().all()
    assert len(rows) == 1 and rows[0].count == 1
    assert not [r for r in caplog.records if "database is locked" in r.getMessage() or "record_call failed" in r.getMessage()]


def test_record_call_gives_up_after_three_locked_attempts_but_never_raises(monkeypatch, caplog, metrics_factory):
    """B7: after LOCK_RETRY_ATTEMPTS locked attempts the error is only logged as a
    warning - record_call still never raises."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    attempts = {"n": 0}

    def always_locked(day, minute, family, outcome):
        attempts["n"] += 1
        raise OperationalError("INSERT INTO api_call_counters ...", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(metrics_mod, "_upsert_counter", always_locked)
    monkeypatch.setattr(metrics_mod.time, "sleep", lambda _s: None)
    with caplog.at_level("WARNING"):
        metrics_mod.record_call("playlists", "ok")  # must not raise
    assert attempts["n"] == metrics_mod.LOCK_RETRY_ATTEMPTS == 3
    assert any("record_call failed" in r.getMessage() for r in caplog.records)


def test_record_call_never_raises(monkeypatch, db):
    def broken_factory():
        raise RuntimeError("no db")

    monkeypatch.setattr("app.db.get_session_factory", broken_factory)
    _real_record_call("search", "ok")  # must only log, not raise


def test_record_call_parallel_threads_single_atomic_upsert(monkeypatch, caplog):
    """MOD-401 (D-091) regression: 8 threads hitting record_call for the same
    (day, minute, family, outcome) bucket at the same time must end with exactly
    one row with count == 8 and no IntegrityError warning - the single atomic
    SQLite upsert replaces the old SELECT-then-INSERT race."""
    import threading

    for suffix in ("", "-wal", "-shm"):
        _pl.Path(f"/tmp/lan-playlist-test-{_XDIST}-metrics-parallel.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(
        f"sqlite:////tmp/lan-playlist-test-{_XDIST}-metrics-parallel.db",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("app.db.get_session_factory", lambda: factory)
    monkeypatch.setattr(metrics_mod, "record_call", _real_record_call)

    threads_count = 8
    barrier = threading.Barrier(threads_count)

    def worker():
        barrier.wait()  # maximize the collision window
        _real_record_call("player", "ok")

    with caplog.at_level("WARNING"):
        threads = [threading.Thread(target=worker) for _ in range(threads_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    db = factory()
    rows = db.execute(select(ApiCallCounter).where(ApiCallCounter.family == "player", ApiCallCounter.outcome == "ok")).scalars().all()
    assert len(rows) == 1
    assert rows[0].count == threads_count
    assert not [r for r in caplog.records if r.levelname == "WARNING" and "record_call failed" in r.message]
    db.close()


def test_client_records_outcomes_per_response(monkeypatch):
    recorded = []
    monkeypatch.setattr(metrics_mod, "record_call", lambda family, outcome: recorded.append((family, outcome)))
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"id": "t"})
        if calls["n"] == 2:
            return httpx.Response(429, headers={"Retry-After": "500"}, json={"error": {"status": 429, "message": "rate limit"}})
        if calls["n"] == 3:
            return httpx.Response(429, headers={"Retry-After": "65000"}, json={"error": {"status": 429, "message": "Too many requests", "reason": "QUOTA_EXCEEDED"}})
        return httpx.Response(500)

    async def no_sleep(_s):
        return None

    monkeypatch.setattr("app.spotify.client.asyncio.sleep", no_sleep)
    client = SpotifyClient(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    import asyncio

    asyncio.run(client.get_track("t", token="tok"))  # ok
    with pytest.raises(Exception):
        asyncio.run(client.get_track("t", token="tok"))  # classic 429, Retry-After > 120 -> RateLimitedError
    with pytest.raises(Exception):
        asyncio.run(client.search_tracks("q", 0, token="tok"))  # QUOTA_EXCEEDED
    with pytest.raises(Exception):
        asyncio.run(client.get_track("t", token="tok"))  # 500
    assert ("tracks", "ok") in recorded
    assert ("tracks", "rate_limited") in recorded
    assert ("search", "quota_exceeded") in recorded
    assert ("tracks", "error") in recorded
    cooldowns.reset()
    # cooldown short-circuit: no network call and no recording
    cooldowns.mark("tracks", 600)
    calls["n"] = 0
    with pytest.raises(QuotaActiveError):
        asyncio.run(client.get_track("t", token="tok"))
    assert calls["n"] == 0 and len(recorded) == 4


def test_api_calls_day_curve_and_range(metrics_factory):
    db = metrics_factory
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    tz = ZoneInfo(event.timezone)
    now = datetime.now(tz)
    day = now.strftime("%Y-%m-%d")
    db.add(ApiCallCounter(day=day, minute=now.hour * 60 + now.minute, family="playlists", outcome="ok", count=2))
    db.add(ApiCallCounter(day=day, minute=now.hour * 60 + now.minute, family="search", outcome="ok", count=1))
    db.add(ApiCallCounter(day=day, minute=now.hour * 60 + now.minute, family="playlists", outcome="error", count=1))
    db.commit()
    result = stats.api_calls_day(db, None)
    assert result["day"] == day
    assert len(result["days"]) == 14 and result["days"][0] == day
    assert len(result["minutes"]) == 1440
    assert result["minutes"][0]["minute"] == "00:00"
    assert result["minutes"][1439]["minute"] == "23:59"
    point = next(m for m in result["minutes"] if m["counts"])
    assert point["counts"] == {"playlists": 3, "search": 1}  # summed over outcomes
    assert point["minute"] == f"{now.hour:02d}:{now.minute:02d}"
    with pytest.raises(ValueError):
        stats.api_calls_day(db, (now.date() - timedelta(days=20)).isoformat())
    with pytest.raises(ValueError):
        stats.api_calls_day(db, (now.date() + timedelta(days=1)).isoformat())


def test_api_calls_hour_aggregation(metrics_factory):
    db = metrics_factory
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    tz = ZoneInfo(event.timezone)
    now = datetime.now(tz)
    prev = now - timedelta(hours=1)
    today = now.strftime("%Y-%m-%d")
    prev_day = prev.strftime("%Y-%m-%d")
    db.add(ApiCallCounter(day=today, minute=now.hour * 60 + now.minute, family="player", outcome="ok", count=4))
    db.add(ApiCallCounter(day=today, minute=now.hour * 60 + now.minute, family="playlists", outcome="ok", count=2))
    db.add(ApiCallCounter(day=prev_day, minute=prev.hour * 60 + prev.minute, family="player", outcome="ok", count=7))
    db.commit()
    hour = stats.api_calls_hour(db)
    assert hour["current"] == 6
    assert hour["previous"] == 7
    assert hour["current_by_family"] == {"player": 4, "playlists": 2}
    # D-460: previous hour also carries the per-family breakdown
    assert hour["previous_by_family"] == {"player": 7}
    live = stats.live_stats(db, event.id)
    assert live["api_calls_hour"]["current"] == 6
    assert live["api_calls_hour"]["previous_by_family"] == {"player": 7}


# --- endpoint level ---


@pytest.fixture()
def api_client(file_db):
    db = file_db
    app = create_app()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200, r.text


def test_api_calls_endpoint_default_day_and_422(api_client, file_db):
    _login(api_client)
    r = api_client.get("/api/admin/stats/api-calls")
    assert r.status_code == 200
    body = r.json()
    assert len(body["minutes"]) == 1440 and len(body["days"]) == 14
    tz = ZoneInfo("Europe/Berlin")
    assert body["day"] == datetime.now(tz).strftime("%Y-%m-%d")
    old = (datetime.now(tz).date() - timedelta(days=30)).isoformat()
    r = api_client.get(f"/api/admin/stats/api-calls?day={old}")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_day"
    future = (datetime.now(tz).date() + timedelta(days=1)).isoformat()
    r = api_client.get(f"/api/admin/stats/api-calls?day={future}")
    assert r.status_code == 422


def test_api_calls_endpoint_requires_permission(api_client, file_db):
    r = api_client.get("/api/admin/stats/api-calls")  # not logged in
    assert r.status_code in (401, 403)


def test_live_stats_endpoint_includes_api_calls_hour(api_client, file_db):
    db = file_db
    event = db.execute(select(Event).where(Event.status == "active")).scalars().first()
    tz = ZoneInfo(event.timezone)
    now = datetime.now(tz)
    db.add(ApiCallCounter(day=now.strftime("%Y-%m-%d"), minute=now.hour * 60 + now.minute, family="player", outcome="ok", count=3))
    db.commit()
    _login(api_client)
    r = api_client.get("/api/admin/stats/live")
    assert r.status_code == 200
    assert r.json()["api_calls_hour"]["current"] == 3
    assert r.json()["api_calls_hour"]["current_by_family"] == {"player": 3}
