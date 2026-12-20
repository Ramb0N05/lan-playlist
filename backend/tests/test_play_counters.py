"""D-457 tests: persistent play counters (song_play_counters), the exactly-once rating
transitions at the record_daemon_play_seconds hook, the idempotent startup backfill,
charts reading from the counters (removed songs keep their last known values) and the
DB-only play-info endpoint (plays/partial_plays/last_plays/eta_ms)."""

import os
import sys
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("ADMIN_USERNAME", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin-password-123")
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ["DATABASE_URL"] = "sqlite:////tmp/lan-playlist-test-playcounters.db"

import pathlib as _pl

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base, get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AppSetting, Event, PlaybackDevice, PlayConfirmedSecond, PlayHistory, Song, SongPlayCounter, User  # noqa: E402
from app.routes.public import public_stats_charts  # noqa: E402
from app.scheduler.jobs import record_daemon_play_seconds, record_play_observation  # noqa: E402
from app.services.playback import hash_token  # noqa: E402
from app.services.play_counters import backfill_play_counters  # noqa: E402
from app.timeutil import to_iso  # noqa: E402
from tests.conftest import seed_roles  # noqa: E402


@pytest.fixture()
def db():
    for suffix in ("", "-wal", "-shm"):
        p = _pl.Path(f"/tmp/lan-playlist-test-playcounters-fixture.db{suffix}")
        if p.exists():
            p.unlink()
    engine = create_engine("sqlite:////tmp/lan-playlist-test-playcounters-fixture.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    seed_roles(session)
    now = datetime.now(timezone.utc)
    session.add(User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now)))
    session.add(PlaybackDevice(name="PC", device_token_hash=hash_token("tok"), restart_on_exit=1, created_at=to_iso(now)))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def event(db):
    from datetime import timedelta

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
    from app.models import EventConfig

    db.add(EventConfig(
        event_id=e.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8,
        bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=0,
        gaming_required=0, budget_reset_mode="additive", sunrise_source="sunrise",
    ))
    db.commit()
    return e


def _song(db, event, tid, position, duration_ms=100_000, title=None):
    s = Song(
        event_id=event.id, spotify_track_id=tid, title=title or f"Song {tid}", artist="A",
        duration_ms=duration_ms, added_by_user_id=None,
        added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=position,
    )
    db.add(s)
    db.commit()
    return s


def _counter(db, event, tid):
    return db.get(SongPlayCounter, (event.id, tid))


@pytest.fixture()
def client(db):
    app = create_app()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# --- exactly-once rating transitions at the natural hook ---


def test_counter_partial_then_full_no_double_count(db, event):
    _song(db, event, "tA", 1, duration_ms=100_000)  # 100 s, threshold 0.98 -> 98 s full
    record_play_observation(db, event.id, "tA", observed_via="daemon")
    db.commit()
    record_daemon_play_seconds(db, event.id, "tA", 0, 50_000)  # 50 s confirmed -> partial
    db.commit()
    c = _counter(db, event, "tA")
    assert c.partial_plays == 1 and c.plays == 0
    ph = db.execute(select(PlayHistory).where(PlayHistory.spotify_track_id == "tA")).scalars().first()
    assert ph.rating == "partial"
    # resend of the same report: no double count
    record_daemon_play_seconds(db, event.id, "tA", 0, 50_000)
    db.commit()
    c = _counter(db, event, "tA")
    assert c.partial_plays == 1 and c.plays == 0
    # crossing the threshold: full -> plays + 1, partial - 1 (was partial)
    record_daemon_play_seconds(db, event.id, "tA", 50_000, 99_000)  # seconds 51..99 -> 99 confirmed
    db.commit()
    c = _counter(db, event, "tA")
    assert c.plays == 1 and c.partial_plays == 0
    ph = db.execute(select(PlayHistory).where(PlayHistory.spotify_track_id == "tA")).scalars().first()
    assert ph.rating == "full"
    # further reports on a full row: never counted again
    record_daemon_play_seconds(db, event.id, "tA", 99_000, 99_900)
    db.commit()
    c = _counter(db, event, "tA")
    assert c.plays == 1 and c.partial_plays == 0


def test_counter_unrated_to_full_directly(db, event):
    _song(db, event, "tB", 1, duration_ms=10_000)  # 10 s song, 98 % -> 9.8 s -> 10 confirmed = full
    record_play_observation(db, event.id, "tB", observed_via="daemon")
    db.commit()
    record_daemon_play_seconds(db, event.id, "tB", 0, 10_000)
    db.commit()
    c = _counter(db, event, "tB")
    assert c.plays == 1 and c.partial_plays == 0  # unrated -> full directly, no partial detour


# --- startup backfill: same rating logic, idempotent ---


def test_backfill_rates_existing_rows_once(db, event):
    s = _song(db, event, "tC", 1, duration_ms=100_000)
    ph1 = PlayHistory(event_id=event.id, song_id=s.id, spotify_track_id="tC", started_at=to_iso(datetime.now(timezone.utc)), observed_via="daemon")
    ph2 = PlayHistory(event_id=event.id, song_id=s.id, spotify_track_id="tC", started_at=to_iso(datetime.now(timezone.utc)), observed_via="daemon")
    db.add_all([ph1, ph2])
    db.commit()
    for sec in range(99):  # ph1: 99/100 = full
        db.add(PlayConfirmedSecond(play_history_id=ph1.id, second=sec))
    for sec in range(10):  # ph2: 10/100 = partial
        db.add(PlayConfirmedSecond(play_history_id=ph2.id, second=sec))
    db.commit()
    assert backfill_play_counters(db) == 2
    c = _counter(db, event, "tC")
    assert c.plays == 1 and c.partial_plays == 1
    assert c.last_title == s.title and c.last_position == 1
    # second run is a no-op (persisted rating state)
    assert backfill_play_counters(db) == 0
    c = _counter(db, event, "tC")
    assert c.plays == 1 and c.partial_plays == 1


# --- charts read the counters; removed songs keep their last known values ---


def test_charts_list_counters_and_removed_songs(db, event):
    s1 = _song(db, event, "tD", 1, duration_ms=10_000, title="Erster")
    s2 = _song(db, event, "tE", 2, duration_ms=10_000, title="Zweiter")
    for tid in ("tD", "tE"):
        record_play_observation(db, event.id, tid, observed_via="daemon")
        record_daemon_play_seconds(db, event.id, tid, 0, 10_000)  # full play each
    db.commit()
    # simulate the playlist-sync removal of song 2 (play_history rows deleted, counter stays)
    db.execute(select(PlayHistory).where(PlayHistory.song_id == s2.id))  # noqa: B018 - read check
    from sqlalchemy import delete

    db.execute(delete(PlayHistory).where(PlayHistory.song_id == s2.id))
    db.delete(s2)
    db.commit()
    charts = public_stats_charts(db)
    plays = {p["title"]: p for p in charts["plays_per_song"]}
    assert plays["Erster"]["plays"] == 1 and plays["Erster"]["position"] == 1 and plays["Erster"]["removed"] is False
    # R6: a track no longer in the queue is still listed with its counter stand, but
    # removed=true and position=null (no duplicate position numbers)
    assert plays["Zweiter"]["plays"] == 1 and plays["Zweiter"]["position"] is None and plays["Zweiter"]["removed"] is True
    # a queue song without any play is listed with 0
    _song(db, event, "tF", 2, duration_ms=5_000, title="Dritter")
    db.commit()
    charts = public_stats_charts(db)
    plays = {p["title"]: p for p in charts["plays_per_song"]}
    assert plays["Dritter"]["plays"] == 0
    # sorting unchanged: plays desc, then position asc, removed (no position) last among equals
    assert [p["title"] for p in charts["plays_per_song"]] == ["Erster", "Zweiter", "Dritter"]
    # R6: partial plays carry the same removed/position shape
    partials = {p["title"]: p for p in charts["partial_plays_per_song"]}
    assert partials["Zweiter"]["position"] is None and partials["Zweiter"]["removed"] is True


def test_r6_charts_removed_queue_song_has_null_position_and_no_duplicate_positions(db, event):
    """R6: a song still in the queue but marked removed (removed_at set) appears in both
    charts with removed=true and position=null; only active songs keep their numbers."""
    s1 = _song(db, event, "tG", 1, duration_ms=10_000, title="Aktiv")
    s2 = _song(db, event, "tH", 2, duration_ms=10_000, title="Entfernt")
    s2.removed_at = to_iso(datetime.now(timezone.utc))  # played + left the Spotify playlist
    db.commit()
    for tid in ("tG", "tH"):
        record_play_observation(db, event.id, tid, observed_via="daemon")
        record_daemon_play_seconds(db, event.id, tid, 0, 10_000)
    db.commit()
    charts = public_stats_charts(db)
    for key in ("plays_per_song", "partial_plays_per_song"):
        rows = {p["title"]: p for p in charts[key]}
        assert rows["Aktiv"]["position"] == 1 and rows["Aktiv"]["removed"] is False
        assert rows["Entfernt"]["position"] is None and rows["Entfernt"]["removed"] is True
        positions = [p["position"] for p in charts[key] if p["position"] is not None]
        assert len(positions) == len(set(positions))  # never duplicated


# --- play-info endpoint (DB-only) ---


def _watchdog(db, track_id, progress_ms=1_000):
    db.add(AppSetting(key="watchdog_last", value='{"ts":"%s","warnings":[],"playing":true,"paused":false,"current_track":"%s","progress_ms":%d}' % (to_iso(datetime.now(timezone.utc)), track_id, progress_ms)))
    db.commit()


def test_play_info_404_for_unknown_song(client, db, event):
    r = client.get("/api/public/songs/9999/play-info")
    assert r.status_code == 404


def test_play_info_fields_and_eta_tree(client, db, event):
    s1 = _song(db, event, "tG", 1, duration_ms=100_000, title="Aktuell")
    s2 = _song(db, event, "tH", 2, duration_ms=30_000, title="Mitte")
    s3 = _song(db, event, "tI", 3, duration_ms=20_000, title="Ziel")
    for tid in ("tG", "tH"):
        record_play_observation(db, event.id, tid, observed_via="daemon")
        record_daemon_play_seconds(db, event.id, tid, 0, 10_000)  # 10/100 and 10/30 s -> partial
    # three more play rows for tG -> 4 rows total, last_plays is capped at 3, newest first
    for _ in range(3):
        db.add(PlayHistory(event_id=event.id, song_id=s1.id, spotify_track_id="tG", started_at=to_iso(datetime.now(timezone.utc)), observed_via="daemon"))
    db.commit()
    _watchdog(db, "tG", progress_ms=40_000)  # tG currently playing at 40 s of 100 s

    # D-465: currently playing song -> cyclic eta = total queue runtime minus position_ms
    # (queue: 100 s + 30 s + 20 s = 150 s; playing at 40 s -> 110 s)
    r = client.get(f"/api/public/songs/{s1.id}/play-info")
    assert r.status_code == 200
    body = r.json()
    assert body["partial_plays"] == 1 and body["plays"] == 0
    assert len(body["last_plays"]) == 3  # capped at 3 started_at values
    assert body["last_plays"] == sorted(body["last_plays"], reverse=True)  # descending
    assert body["eta_ms"] == 110_000

    # t = c+1: remaining of current (100-40 s) only, nothing strictly between -> 60 s
    r = client.get(f"/api/public/songs/{s2.id}/play-info")
    assert r.json()["eta_ms"] == 60_000
    # target at position 3: remaining 60 s + tH 30 s between -> 90 s
    r = client.get(f"/api/public/songs/{s3.id}/play-info")
    assert r.json()["eta_ms"] == 90_000
    assert r.json()["plays"] == 0 and r.json()["partial_plays"] == 0 and r.json()["last_plays"] == []

    # song of another event -> eta null, counters still answered
    from app.models import Event

    other = Event(name="Alt", start_ts=to_iso(datetime.now(timezone.utc)), end_ts=to_iso(datetime.now(timezone.utc)),
                  latest_add_time=None, active_playlist_id="px", status="finished",
                  location_lat=1.0, location_lng=1.0, timezone="UTC", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(other)
    db.commit()
    s_other = Song(event_id=other.id, spotify_track_id="tZ", title="Alt", artist="A", duration_ms=1000,
                   added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1)
    db.add(s_other)
    db.commit()
    r = client.get(f"/api/public/songs/{s_other.id}/play-info")
    assert r.status_code == 200
    assert r.json()["eta_ms"] is None


def test_play_info_eta_cyclic_wrap(client, db, event):
    """D-465: the queue is cyclic - targets at or before the current position wrap around."""
    s1 = _song(db, event, "tW", 1, duration_ms=100_000, title="Erster")
    s2 = _song(db, event, "tX", 2, duration_ms=30_000, title="Zweiter")
    s3 = _song(db, event, "tY", 3, duration_ms=20_000, title="Letzter")
    # last song (position 3) currently playing at 10 s of 20 s -> rem = 10 s, total = 150 s
    _watchdog(db, "tY", progress_ms=10_000)
    # t == c: exactly total queue runtime minus position_ms
    assert client.get(f"/api/public/songs/{s3.id}/play-info").json()["eta_ms"] == 140_000
    # t = c+1 does not exist (c is last) - t < c: rem + all songs after c (none) + all before t
    # target position 2: eta = rem 10 s + songs after pos 3 (none) + songs before pos 2 (pos 1: 100 s)
    assert client.get(f"/api/public/songs/{s2.id}/play-info").json()["eta_ms"] == 110_000
    # wrap: last song playing, target position 1 -> rem only (nothing after pos 3, nothing before pos 1)
    assert client.get(f"/api/public/songs/{s1.id}/play-info").json()["eta_ms"] == 10_000
    # no current song: eta = sum of positions 1..t-1
    wd_row = db.execute(select(AppSetting).where(AppSetting.key == "watchdog_last")).scalar_one()
    wd_row.value = '{"ts":"%s","warnings":[],"playing":false,"current_track":null,"progress_ms":0}' % to_iso(datetime.now(timezone.utc))
    db.commit()
    assert client.get(f"/api/public/songs/{s3.id}/play-info").json()["eta_ms"] == 130_000  # 100 s + 30 s
    assert client.get(f"/api/public/songs/{s1.id}/play-info").json()["eta_ms"] == 0


# --- D-458: additive detail-dialog fields in the affected endpoints (DB-only) ---


async def test_monitoring_current_track_detail_fields(db, event):
    from app.services.playback import get_monitoring_status

    s = _song(db, event, "tM", 1, duration_ms=60_000, title="Mon Song")
    db.add(AppSetting(key="watchdog_last", value='{"ts":"%s","warnings":[],"playing":true,"current_track":"tM","progress_ms":1000}' % to_iso(datetime.now(timezone.utc))))
    db.commit()
    status = await get_monitoring_status(db)
    ct = status["current_track"]
    assert ct["song_id"] == s.id
    assert ct["position"] == 1
    assert ct["privileged"] is True  # no added_by_user_id
    assert ct["default_role"] == "user"
    assert "added_by_role" in ct and "added_by_role_display_name" in ct


def test_my_overview_song_detail_fields(db, event):
    from app.auth.passwords import hash_password
    from app.models import User
    from app.routes.user import my_overview

    u = User(username="carol", role="user", password_hash=hash_password("pw"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc)))
    db.add(u)
    db.commit()
    s = Song(event_id=event.id, spotify_track_id="tN", title="Own", artist="B", duration_ms=5000,
             added_by_user_id=u.id, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1)
    db.add(s)
    db.commit()
    ov = my_overview(user=u, db=db)
    song = ov["songs"][0]
    assert song["id"] == s.id
    assert song["added_by"] == "carol"
    assert song["added_by_role"] == "user"
    assert song["default_role"] == "user"
    assert "cover_url_300" in song and "added_by_role_display_name" in song


# --- D-462: day_index in the public status (drives the logo motif rotation) ---


def test_public_status_day_index(client, db, event):
    r = client.get("/api/public/status")
    assert r.status_code == 200
    assert r.json()["day_index"] == 1  # active event, no sunrise applied yet
    # simulate an applied day 3
    db.add(AppSetting(key=f"sunrise_applied_{event.id}", value="3"))
    db.commit()
    assert client.get("/api/public/status").json()["day_index"] == 3


def test_public_status_day_index_zero_without_event(client, db, event):
    event.status = "finished"
    db.commit()
    r = client.get("/api/public/status")
    assert r.status_code == 200
    assert r.json()["day_index"] == 0


# --- D-601: admin endpoint clears all play counters of the active event ---


def test_d601_clear_play_counters_resets_plays_and_partials(db, event):
    from app.services.play_counters import bump_counter, clear_play_counters

    _song(db, event, "tC", 1)
    _song(db, event, "tD", 2)
    bump_counter(db, event.id, "tC", plays=3, partial_plays=2)
    bump_counter(db, event.id, "tD", plays=1, partial_plays=5)
    db.commit()
    n = clear_play_counters(db, event.id)
    db.commit()
    assert n == 2
    for tid in ("tC", "tD"):
        c = _counter(db, event, tid)
        assert c.plays == 0 and c.partial_plays == 0
    # other events are untouched
    from datetime import timedelta as _td

    other = Event(name="Alt", start_ts=to_iso(datetime.now(timezone.utc) - _td(days=10)),
                  end_ts=to_iso(datetime.now(timezone.utc) - _td(days=9)), latest_add_time=None,
                  active_playlist_id="pl-old", status="finished",
                  location_lat=1.0, location_lng=1.0, timezone="Europe/Berlin",
                  created_at=to_iso(datetime.now(timezone.utc)))
    db.add(other)
    db.commit()
    bump_counter(db, other.id, "tC", plays=7, partial_plays=1)
    db.commit()
    assert clear_play_counters(db, event.id) == 2  # all rows of the event are always (re-)cleared
    assert _counter(db, other, "tC").plays == 7  # other event untouched


def test_d601_clear_endpoint_clears_and_audits(client, db, event):
    import json

    from app.models import AuditLog
    from app.services.play_counters import bump_counter

    bump_counter(db, event.id, "tC", plays=2, partial_plays=1)
    bump_counter(db, event.id, "tD", plays=4, partial_plays=0)
    db.commit()
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200
    r = client.post("/api/admin/playlist/play-stats/clear")
    assert r.status_code == 200
    assert r.json() == {"cleared": 2, "removed_songs_deleted": 0}
    db.commit()
    for tid in ("tC", "tD"):
        c = _counter(db, event, tid)
        assert c.plays == 0 and c.partial_plays == 0
    entries = db.execute(select(AuditLog).where(AuditLog.action == "play_stats_clear")).scalars().all()
    assert len(entries) == 1
    payload = json.loads(entries[0].payload_json)
    assert payload["event_id"] == event.id and payload["cleared"] == 2


def test_d601_clear_endpoint_permission_and_no_event(client, db, event):
    from app.auth.passwords import hash_password
    from app.models import User

    db.add(User(username="plain", role="user", password_hash=hash_password("user-password-123"), login_disabled=0, created_at=to_iso(datetime.now(timezone.utc))))
    db.commit()
    r = client.post("/api/auth/login", json={"username": "plain", "password": "user-password-123"})
    assert r.status_code == 200
    assert client.post("/api/admin/playlist/play-stats/clear").status_code == 403
    # no active event -> clean 404
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password-123"})
    assert r.status_code == 200
    event.status = "finished"
    db.commit()
    r = client.post("/api/admin/playlist/play-stats/clear")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "no_event"
