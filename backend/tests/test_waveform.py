"""D-453 waveform tests: bucketing, audio_analysis family, quota postponement,
failed-fetch 24 h retry lock, DB-only public endpoint, play-history trigger.

No real Spotify call anywhere (S-03): the client is faked.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import Song, TrackWaveform
from app.scheduler import jobs
from app.services import waveform as wf
from app.spotify.quota import FAMILY_AUDIO_ANALYSIS, cooldowns, endpoint_family
from app.spotify.client import QuotaActiveError, SpotifyError


def _segments():
    # 10 s track, 10 segments of 1 s, loudness rising -10 .. -1 dB
    return [{"start": float(i), "duration": 1.0, "loudness": -10.0 + i} for i in range(10)]


# --- bucketing ---


def test_compute_buckets_min_max_normalized_300_ints():
    buckets = wf.compute_buckets(_segments(), duration_ms=10_000)
    assert buckets is not None and len(buckets) == wf.BUCKET_COUNT == 300
    assert all(isinstance(b, int) and 0 <= b <= 255 for b in buckets)
    assert min(buckets) == 0 and max(buckets) == 255  # min-max normalized per track
    # first bucket holds the first (quietest) segment -> 0, last the loudest -> 255
    assert buckets[0] == 0 and buckets[-1] == 255


def test_compute_buckets_max_of_overlapping_segments():
    # two overlapping segments in the same bucket region: the louder one wins
    segs = [
        {"start": 0.0, "duration": 2.0, "loudness": -20.0},
        {"start": 1.0, "duration": 2.0, "loudness": -5.0},
        {"start": 8.0, "duration": 2.0, "loudness": -10.0},
    ]
    buckets = wf.compute_buckets(segs, duration_ms=10_000)
    assert buckets is not None
    assert buckets[0] == 0          # -20 dB is the track min
    assert buckets[30] == 255       # bucket of the -5 dB segment start (1.0 s -> bucket 30) is the track max
    assert buckets[299] == round((-10.0 + 20.0) / 15.0 * 255)  # last bucket holds only the -10 dB segment


def test_compute_buckets_empty_or_no_duration_returns_none():
    assert wf.compute_buckets([], 10_000) is None
    assert wf.compute_buckets(_segments(), 0) is None
    assert wf.compute_buckets([{"start": 0.0, "duration": 1.0}], 10_000) is None  # no loudness


def test_endpoint_family_audio_analysis():
    assert endpoint_family("/audio-analysis/abc123") == FAMILY_AUDIO_ANALYSIS == "audio_analysis"
    assert endpoint_family("/audio-analysis") == FAMILY_AUDIO_ANALYSIS


# --- fetch + store ---


class _FakeClient:
    def __init__(self, analysis=None, exc=None):
        self.analysis = analysis
        self.exc = exc
        self.calls = 0

    async def get_audio_analysis(self, track_id, token):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.analysis


@pytest.fixture()
def song(db, event):
    s = Song(event_id=event.id, spotify_track_id="trk-wave", title="Wave", artist="A", duration_ms=10_000, added_by_user_id=None, added_at="2026-01-01T00:00:00+00:00", position_in_playlist=1)
    db.add(s)
    db.commit()
    return s


async def test_fetch_and_store_ok(db, song):
    client = _FakeClient(analysis={"segments": _segments()})
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    row = await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now)
    assert row is not None and row.status == "ok"
    buckets = json.loads(row.buckets)
    assert len(buckets) == 300 and max(buckets) == 255 and min(buckets) == 0
    assert row.last_attempt_at is not None
    # second call: already ok -> no new fetch
    row2 = await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now + timedelta(hours=1))
    assert client.calls == 1 and row2.status == "ok"


async def test_failed_fetch_marks_failed_and_locks_24h(db, song):
    client = _FakeClient(exc=SpotifyError("404", status=404))
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    row = await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now)
    assert row is not None and row.status == "failed" and row.buckets == "[]"
    # within 24 h: no retry
    await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now + timedelta(hours=23))
    assert client.calls == 1
    # after 24 h: retry happens
    client2 = _FakeClient(analysis={"segments": _segments()})
    row2 = await wf.fetch_and_store_waveform(db, client2, "trk-wave", "tok", now=now + timedelta(hours=25))
    assert client2.calls == 1 and row2.status == "ok"


async def test_quota_cooldown_postpones_without_failed_lock(db, song):
    client = _FakeClient(exc=QuotaActiveError(FAMILY_AUDIO_ANALYSIS, 3600))
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    result = await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now)
    assert result is None  # postponed cleanly
    assert db.get(TrackWaveform, "trk-wave") is None  # NO failed row -> no 24 h lock
    # the family really is audio_analysis: a marked cooldown short-circuits the client
    cooldowns.reset()
    cooldowns.mark(FAMILY_AUDIO_ANALYSIS, 3600)
    from app.spotify.client import SpotifyClient
    import httpx

    def boom(request):
        raise AssertionError("network call must not happen during a cooldown")

    c = SpotifyClient(http=httpx.MockTransport(boom))
    with pytest.raises(QuotaActiveError):
        await c.get_audio_analysis("trk-wave", "tok")
    cooldowns.reset()


# --- DB-only public endpoint ---


def test_public_waveforms_endpoint_only_ok(db, song):
    from app.routes import public as public_routes

    ok = TrackWaveform(spotify_track_id="trk-wave", buckets=json.dumps([1] * 300), status="ok", last_attempt_at=None, created_at="2026-01-01T00:00:00+00:00")
    failed = TrackWaveform(spotify_track_id="trk-bad", buckets="[]", status="failed", last_attempt_at=None, created_at="2026-01-01T00:00:00+00:00")
    db.add_all([ok, failed])
    db.commit()
    res = public_routes.public_waveforms(ids="trk-wave,trk-bad,trk-unknown", db=db)
    assert list(res["waveforms"].keys()) == ["trk-wave"]
    assert res["waveforms"]["trk-wave"] == [1] * 300


# --- trigger on first PlayHistory row ---


def test_record_play_observation_triggers_waveform_fetch(db, event, monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", True)
    monkeypatch.setattr(jobs, "maybe_schedule_waveform_fetch", lambda tid: calls.append(tid) or True)
    song = Song(event_id=event.id, spotify_track_id="trk-trig", title="T", artist="A", duration_ms=1000, added_by_user_id=None, added_at="2026-01-01T00:00:00+00:00", position_in_playlist=1)
    db.add(song)
    db.commit()
    entry = jobs.record_play_observation(db, event.id, "trk-trig", observed_via="web_api")
    assert entry is not None
    assert calls == ["trk-trig"]
    # same track again -> no new row, no new trigger
    entry2 = jobs.record_play_observation(db, event.id, "trk-trig", observed_via="web_api")
    assert entry2 is None and calls == ["trk-trig"]


def test_maybe_schedule_waveform_fetch_no_loop_noop(monkeypatch):
    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", True)
    assert jobs.maybe_schedule_waveform_fetch("x") is False  # no running event loop here
    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", False)


async def test_maybe_schedule_waveform_fetch_creates_task(monkeypatch):
    from types import SimpleNamespace

    # D-490: the api fetch gate needs mode "api" explicitly now (default is daemon)
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(waveform_source="api"))
    monkeypatch.setattr(jobs, "_waveform_trigger_enabled", True)
    scheduled = []

    async def fake_task(tid):
        scheduled.append(tid)

    monkeypatch.setattr(jobs, "_waveform_fetch_task", fake_task)
    assert jobs.maybe_schedule_waveform_fetch("trk-async") is True
    import asyncio

    # bounded wait for the scheduled fetch task (no fixed sleep)
    for _ in range(200):
        if scheduled:
            break
        await asyncio.sleep(0.01)
    assert scheduled == ["trk-async"]


# --- D-469: the fetch really runs - token fallback, logging, metrics visibility ---


async def test_fetch_403_marks_failed_locks_24h_and_logs(db, song, caplog):
    from app.spotify.client import ForbiddenError
    import logging

    client = _FakeClient(exc=ForbiddenError())
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    with caplog.at_level(logging.WARNING, logger="app.services.waveform"):
        row = await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now)
    assert row is not None and row.status == "failed" and row.buckets == "[]"
    assert any("403" in r.message and "trk-wave" in r.message for r in caplog.records), [r.message for r in caplog.records]
    # 24 h retry lock: no second attempt within the lock
    await wf.fetch_and_store_waveform(db, client, "trk-wave", "tok", now=now + timedelta(hours=23))
    assert client.calls == 1


async def test_audio_analysis_403_goes_through_request_pipeline_and_metrics(monkeypatch):
    # a real 403 response must be counted via metrics.record_call (family audio_analysis,
    # error outcome) before ForbiddenError is raised - D-469 acceptance
    import httpx

    from app.spotify import metrics
    from app.spotify.client import ForbiddenError, SpotifyClient

    recorded = []
    monkeypatch.setattr(metrics, "record_call", lambda family, outcome: recorded.append((family, outcome)))

    def handler(request):
        return httpx.Response(403, json={"error": {"status": 403, "message": "Forbidden"}})

    client = SpotifyClient(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(ForbiddenError):
        await client.get_audio_analysis("trk-x", "tok")
    assert recorded == [("audio_analysis", metrics.OUTCOME_ERROR)], recorded


async def test_waveform_fetch_task_uses_playback_then_admin_token(db, event, monkeypatch):
    # D-469: the background task falls back playback -> admin so the fetch really runs
    import app.db as db_mod
    import app.services.playback as playback_mod
    import app.spotify.client as client_mod
    from app.services import waveform as waveform_svc

    fetched = []

    async def fake_fetch(db_, client, track_id, token, now=None):
        fetched.append((track_id, token))
        return None

    tokens = {"playback": None, "admin": "tok-admin-fallback"}

    async def fake_token(db_, account, client=None):
        return tokens[account]

    class FakeSpotifyClient:
        pass

    monkeypatch.setattr(db_mod, "get_session_factory", lambda: (lambda: db))
    monkeypatch.setattr(playback_mod, "get_valid_token", fake_token)
    monkeypatch.setattr(client_mod, "SpotifyClient", FakeSpotifyClient)
    monkeypatch.setattr(waveform_svc, "fetch_and_store_waveform", fake_fetch)
    await jobs._waveform_fetch_task("trk-task")
    assert fetched == [("trk-task", "tok-admin-fallback")]


async def test_waveform_fetch_task_logs_when_no_account_has_token(db, event, monkeypatch, caplog):
    # D-469: the former silent None path is logged at INFO with the context (S-03-safe)
    import logging

    import app.db as db_mod
    import app.services.playback as playback_mod
    import app.spotify.client as client_mod
    from app.services import waveform as waveform_svc

    fetched = []

    async def fake_fetch(db_, client, track_id, token, now=None):
        fetched.append(track_id)

    async def no_token(db_, account, client=None):
        return None

    class FakeSpotifyClient:
        pass

    monkeypatch.setattr(db_mod, "get_session_factory", lambda: (lambda: db))
    monkeypatch.setattr(playback_mod, "get_valid_token", no_token)
    monkeypatch.setattr(client_mod, "SpotifyClient", FakeSpotifyClient)
    monkeypatch.setattr(waveform_svc, "fetch_and_store_waveform", fake_fetch)
    with caplog.at_level(logging.INFO, logger="app.scheduler.jobs"):
        await jobs._waveform_fetch_task("trk-none")
    assert fetched == []  # no fetch without any token
    assert any("trk-none" in r.message and "playback" in r.message and "admin" in r.message for r in caplog.records), [
        r.message for r in caplog.records
    ]


async def test_waveform_fetch_task_success_stores_ok(db, event, monkeypatch):
    import app.db as db_mod
    import app.services.playback as playback_mod
    import app.spotify.client as client_mod
    from app.models import TrackWaveform

    song = Song(event_id=event.id, spotify_track_id="trk-ok", title="T", artist="A", duration_ms=10_000,
                added_by_user_id=None, added_at="2026-01-01T00:00:00+00:00", position_in_playlist=1)
    db.add(song)
    db.commit()

    async def fake_token(db_, account, client=None):
        return "tok-pb" if account == "playback" else None

    class FakeSpotifyClient:
        def __init__(self):
            self.calls = 0

        async def get_audio_analysis(self, track_id, token):
            self.calls += 1
            assert token == "tok-pb"  # playback token preferred, no fallback needed
            return {"segments": _segments()}

    monkeypatch.setattr(db_mod, "get_session_factory", lambda: (lambda: db))
    monkeypatch.setattr(playback_mod, "get_valid_token", fake_token)
    monkeypatch.setattr(client_mod, "SpotifyClient", FakeSpotifyClient)
    await jobs._waveform_fetch_task("trk-ok")
    row = db.get(TrackWaveform, "trk-ok")
    assert row is not None and row.status == "ok"
    assert len(json.loads(row.buckets)) == 300
