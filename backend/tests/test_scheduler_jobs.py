"""Scheduler job tests with a mocked clock (step 10 simulation: ANF-004, ANF-012, ANF-110, ANF-042)."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.models import AppSetting, Event, PlaybackDevice, Song, SpotifyAccount, SunriseTime
from app.scheduler import jobs
from app.services import reset_time
from app.timeutil import to_iso


async def test_ensure_sunrise_times_stores_current_and_next_day(db, event, monkeypatch):
    """Block 12: day-current reset rows (current + next event day) with the mode as source;
    a second run inside the 6 h recalc window adds nothing (mocked reset computation)."""
    now = datetime.now(timezone.utc)
    calls = {"n": 0}

    async def fake_compute(ev, cfg, local_day, db=None):
        calls["n"] += 1
        return (now + timedelta(days=calls["n"]), "sunrise")

    monkeypatch.setattr(reset_time, "compute_reset_utc", fake_compute)
    rows = await jobs.ensure_sunrise_times(db, event, now=now)
    assert [r.day_index for r in rows] == [1, 2]
    assert all(r.source == "sunrise" for r in rows)
    assert calls["n"] == 2
    # idempotent within the 6 h recalculation window
    again = await jobs.ensure_sunrise_times(db, event, now=now)
    assert again == [] and calls["n"] == 2
    # after the window the rows are recomputed (updated in place, no duplicates)
    rows3 = await jobs.ensure_sunrise_times(db, event, now=now + timedelta(hours=7))
    assert rows3 == [] and calls["n"] == 4
    all_rows = db.execute(select(SunriseTime).where(SunriseTime.event_id == event.id)).scalars().all()
    assert sorted(r.day_index for r in all_rows) == [1, 2]


async def test_ensure_sunrise_times_time_frozen_writes_no_row(db, event, monkeypatch):
    """Block 12: when the reset cannot be computed (TIME FROZEN), no row is written and
    apply_due_resets leaves the day running."""
    now = datetime.now(timezone.utc)

    async def frozen(ev, cfg, local_day, db=None):
        return None

    monkeypatch.setattr(reset_time, "compute_reset_utc", frozen)
    rows = await jobs.ensure_sunrise_times(db, event, now=now)
    assert rows == []
    assert db.execute(select(SunriseTime)).scalars().all() == []


def test_apply_due_resets_with_mocked_clock(db, event, user):
    from app.models import EventConfig, SunriseTime, UserEventState
    from app.services import budget

    cfg = db.get(EventConfig, event.id)
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    day1 = budget.ensure_state(db, event, cfg, user.id, 1)
    day1.budget_remaining_sec = 42
    db.commit()
    db.add(SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(past), source="sunrise"))
    db.commit()
    import asyncio

    applied = asyncio.run(jobs.apply_due_resets(db, now=datetime.now(timezone.utc)))
    assert applied == [2]
    day2 = db.execute(select(UserEventState).where(UserEventState.day_index == 2, UserEventState.user_id == user.id)).scalar_one()
    assert day2.budget_remaining_sec == 42 + 5 * 60  # additive mode
    # a second reset for day 3 in the past applies as well
    db.add(SunriseTime(event_id=event.id, day_index=3, sunrise_ts=to_iso(past), source="sunrise"))
    db.commit()
    applied = asyncio.run(jobs.apply_due_resets(db, now=datetime.now(timezone.utc)))
    assert applied == [3]


def test_apply_due_resets_skips_future(db, event):
    from app.models import SunriseTime

    future = datetime.now(timezone.utc) + timedelta(days=1)
    db.add(SunriseTime(event_id=event.id, day_index=2, sunrise_ts=to_iso(future), source="sunrise"))
    db.commit()
    import asyncio

    assert asyncio.run(jobs.apply_due_resets(db, now=datetime.now(timezone.utc))) == []


def test_finish_elapsed_events(db, event):
    event.end_ts = to_iso(datetime.now(timezone.utc) - timedelta(minutes=1))
    db.commit()
    finished = jobs.finish_elapsed_events(db, now=datetime.now(timezone.utc))
    assert finished == [event.id]
    assert db.get(Event, event.id).status == "finished"
    # audit entry written (ANF-004)
    from app.models import AuditLog

    entries = db.execute(select(AuditLog).where(AuditLog.action == "event_status_change")).scalars().all()
    assert len(entries) == 1


def test_watchdog_records_play_history(db, event):
    song = Song(event_id=event.id, spotify_track_id="trk1", title="T", artist="A", duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=0)
    db.add(song)
    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="user-read-playback-state")
    db.add(acc)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            return {
                "is_playing": True,
                "device": {"id": "dev1"},
                "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"},
                "item": {"id": "trk1"},
                "progress_ms": 1000,
            }

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    assert result["playing"] is True
    assert result["warnings"] == []
    from app.models import PlayHistory

    hist = db.execute(select(PlayHistory)).scalars().all()
    assert len(hist) == 1 and hist[0].observed_via == "web_api"  # ANF-042


def test_watchdog_warns_on_pause_and_wrong_context(db, event):
    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            return {"is_playing": False, "device": {"id": "d"}, "context": {"uri": "spotify:playlist:other"}, "item": None, "progress_ms": 5}

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    codes = {w["code"] for w in result["warnings"]}
    assert "paused" in codes
    assert "wrong_context" in codes


def test_watchdog_detects_silent_daemon(db, event):
    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(datetime.now(timezone.utc) - timedelta(minutes=10)), spotify_process_status="running", last_report_json="{}", restart_on_exit=1, listener_address="192.168.1.5:9753", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(acc)
    db.add(dev)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            return {"is_playing": True, "device": {"id": "d"}, "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"}, "item": None, "progress_ms": 0}

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    codes = {w["code"] for w in result["warnings"]}
    assert "daemon_silent" in codes  # ANF-110


def test_watchdog_pause_keeps_track_and_marks_paused(db, event):
    """PLA-024: paused playback state still yields current_track/progress_ms, paused=true, no play_history."""
    song = Song(event_id=event.id, spotify_track_id="trk1", title="T", artist="A", duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=0)
    db.add(song)
    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            return {
                "is_playing": False,
                "device": {"id": "dev1"},
                "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"},
                "item": {"id": "trk1"},
                "progress_ms": 4321,
            }

    import asyncio

    from app.models import PlayHistory

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    assert result["playing"] is False
    assert result["paused"] is True
    assert result["current_track"] == "trk1"
    assert result["progress_ms"] == 4321
    hist = db.execute(select(PlayHistory)).scalars().all()
    assert hist == []  # ANF-042: only recorded on actual playback


def test_watchdog_daemon_silent_threshold_follows_config(db, event, monkeypatch):
    """PLA-022: daemon_silent warns after 5 * heartbeat_expected_interval_sec (default 1 -> 5 s)."""
    from app.config import get_settings

    monkeypatch.delenv("HEARTBEAT_EXPECTED_INTERVAL_SEC", raising=False)
    get_settings.cache_clear()
    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    dev = PlaybackDevice(name="pc", device_token_hash="h", last_seen=to_iso(datetime.now(timezone.utc) - timedelta(seconds=10)), spotify_process_status="running", last_report_json="{}", restart_on_exit=1, listener_address="192.168.1.5:9753", created_at=to_iso(datetime.now(timezone.utc)))
    db.add(acc)
    db.add(dev)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            return {"is_playing": True, "device": {"id": "d"}, "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"}, "item": None, "progress_ms": 0}

    import asyncio

    now = datetime.now(timezone.utc)
    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=now))
    codes = {w["code"] for w in result["warnings"]}
    assert "daemon_silent" in codes  # 10 s silence > 5 * 1 s
    # with a 30 s expectation the same 10 s old report is still fresh
    monkeypatch.setenv("HEARTBEAT_EXPECTED_INTERVAL_SEC", "30")
    get_settings.cache_clear()
    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=now))
    codes = {w["code"] for w in result["warnings"]}
    assert "daemon_silent" not in codes
    get_settings.cache_clear()


def test_heartbeat_expected_interval_default_is_one_second():
    from app.config import Settings

    assert Settings().heartbeat_expected_interval_sec == 1  # PLA-022 / NFR-006
    assert Settings().watchdog_interval_sec == 60  # PLA-040: unchanged (NFR-005)


def test_watchdog_calls_spotify_api_once_per_tick(db, event):
    """PLA-040/042: exactly one Get Playback State per watchdog tick; endpoint set unchanged."""
    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    calls = {"n": 0}

    class FakeClient:
        async def get_playback_state(self, token):
            calls["n"] += 1
            return {"is_playing": True, "device": {"id": "d"}, "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"}, "item": None, "progress_ms": 0}

    import asyncio

    asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    assert calls["n"] == 1  # no additional Spotify calls introduced by the 1 s daemon channel


def test_spotify_client_endpoint_set_unchanged():
    """PLA-042: no new Spotify endpoint URLs in the client module (ANF-155 set)."""
    import inspect

    from app.spotify import client as client_mod

    source = inspect.getsource(client_mod)
    endpoints = {line.strip().split()[-1] for line in source.splitlines() if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")) and "/v1/" in line}
    expected = {
        "/v1/tracks/{id}", "/v1/search", "/v1/me/playlists", "/v1/playlists/{id}",
        "/v1/playlists/{id}/items", "/v1/me/player", "/v1/me/player/currently-playing",
        "/v1/me/player/play", "/v1/me/player/pause", "/v1/me/player/volume", "/v1/me/player/next",
        "/v1/me/player/shuffle", "/v1/me/player/repeat",  # D-103, beyond ANF-155
    }
    assert endpoints == expected


def test_watchdog_tick_quota_cooldown_warning_without_spotify_call(db, event):
    """MOD-380/D-075: watchdog_tick with an active player-family cooldown appends a
    quota_cooldown warning (family + remaining minutes) instead of watchdog_error,
    and the client is never successfully called."""
    from app.spotify.client import QuotaActiveError, QuotaExceededError

    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    calls = {"n": 0}

    class FakeClient:
        async def get_playback_state(self, token):
            calls["n"] += 1
            raise QuotaActiveError("player", 1800)

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    codes = {w["code"] for w in result["warnings"]}
    assert "quota_cooldown" in codes
    assert "watchdog_error" not in codes
    warning = next(w for w in result["warnings"] if w["code"] == "quota_cooldown")
    assert "player" in warning["message"] and "30" in warning["message"]  # 1800 s -> ~30 Min.
    assert calls["n"] == 1  # exactly the one (failing) call, no retry


def test_watchdog_tick_quota_exceeded_warning(db, event):
    """MOD-380: a QuotaExceededError from get_playback_state yields the same warning shape."""
    from app.spotify.client import QuotaExceededError

    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),  # MOD-384: valid token, no refresh needed
    authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            raise QuotaExceededError("player", 600)

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    warning = next(w for w in result["warnings"] if w["code"] == "quota_cooldown")
    assert "player" in warning["message"] and "10" in warning["message"]  # 600 s -> ~10 Min.


def test_watchdog_tick_refreshes_expired_token_before_playback_call(db, event):
    """MOD-384 (T2): watchdog_tick obtains the token via get_valid_token - an expired
    stored token is refreshed first and the refreshed token is what reaches the API."""
    past = to_iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    acc = SpotifyAccount(account="playback", access_token="stale-tok", refresh_token="rt", expires_at=past, authorized_at=past, scopes="x")
    db.add(acc)
    db.commit()

    seen = {}

    class FakeClient:
        async def refresh_token(self, refresh_token, client_id, client_secret):
            assert refresh_token == "rt"
            return {"access_token": "fresh-tok", "expires_in": 3600}

        async def get_playback_state(self, token):
            seen["token"] = token
            return {"is_playing": True, "device": {"id": "d"}, "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"}, "item": {"id": "trk1"}, "progress_ms": 0}

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    assert seen["token"] == "fresh-tok", "the raw expired token must not be used (would 401)"
    assert result["playing"] is True and result["warnings"] == []
    db.expire_all()
    assert db.execute(select(SpotifyAccount).where(SpotifyAccount.account == "playback")).scalar_one().access_token == "fresh-tok"


def test_watchdog_tick_without_valid_token_keeps_warning_and_skips_api(db, event):
    """MOD-384 (T2): when get_valid_token yields None (e.g. invalid_grant -> re-auth),
    the tick keeps the no_active_event_or_token warning and never calls the API."""
    from app.spotify.client import InvalidGrantError

    past = to_iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    acc = SpotifyAccount(account="playback", access_token="stale-tok", refresh_token="rt", expires_at=past, authorized_at=past, scopes="x")
    db.add(acc)
    db.commit()

    calls = {"n": 0}

    class FakeClient:
        async def refresh_token(self, refresh_token, client_id, client_secret):
            raise InvalidGrantError("bad refresh token")

        async def get_playback_state(self, token):
            calls["n"] += 1
            return {"is_playing": True}

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    codes = {w["code"] for w in result["warnings"]}
    assert codes == {"no_active_event_or_token"}
    assert calls["n"] == 0
    db.expire_all()
    assert db.execute(select(SpotifyAccount).where(SpotifyAccount.account == "playback")).scalar_one().access_token is None  # re-auth required


def test_watchdog_snapshot_carries_cover_urls(db, event):
    """D-449: watchdog_tick writes the cover URLs from the playback payload (64px variant
    + 300px via pick_cover_300) into the watchdog_last snapshot."""
    import json as _json

    from app.models import AppSetting, SpotifyAccount

    acc = SpotifyAccount(account="playback", access_token="tok", refresh_token="rt", expires_at=to_iso(datetime.now(timezone.utc) + timedelta(hours=1)),
                         authorized_at=to_iso(datetime.now(timezone.utc)), scopes="x")
    db.add(acc)
    db.commit()

    class FakeClient:
        async def get_playback_state(self, token):
            return {
                "is_playing": True,
                "device": {"id": "dev1", "name": "PC"},
                "context": {"uri": f"spotify:playlist:{event.active_playlist_id}"},
                "item": {"id": "trk1", "album": {"images": [
                    {"url": "http://img/640", "width": 640},
                    {"url": "http://img/300", "width": 300},
                    {"url": "http://img/64", "width": 64},
                ]}},
                "progress_ms": 1000,
            }

    import asyncio

    result = asyncio.run(jobs.watchdog_tick(db, FakeClient(), now=datetime.now(timezone.utc)))
    assert result["current_cover_url"] == "http://img/64"
    assert result["current_cover_url_300"] == "http://img/300"
    snap = _json.loads(db.get(AppSetting, "watchdog_last").value)
    assert snap["current_cover_url"] == "http://img/64"
    assert snap["current_cover_url_300"] == "http://img/300"
