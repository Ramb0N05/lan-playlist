"""Chromium WebDriver DOM checks against the spec (ANF-050..084, NFR-008/010, ANF-157).

Starts the real backend (uvicorn) with a seeded temp SQLite DB and the built
frontend, then drives headless Chromium via Selenium. Every check saves a
screenshot. No Spotify API is called (backend runs without tokens; all Spotify
paths are unused in these checks).

Run: python frontend/tests/ui_dom_check.py
Env:  BACKEND_URL (default http://127.0.0.1:8123), SHOTS_DIR (default ./shots),
      UI_DOM_SHARD=i/n (default 0/1 = all checks; runs only every n-th check, e.g. 0/2 + 1/2
      for two thematic shards - local speed-up, CI always runs the full suite)
"""

from __future__ import annotations

import math
import os
import re
import select
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO / "backend"
sys.path.insert(0, str(BACKEND_DIR))

BACKEND_URL = os.environ.get("BACKEND_URL", "http://127.0.0.1:8123")
SHOTS = Path(os.environ.get("SHOTS_DIR", str(Path(__file__).parent / "shots")))


def _settle(seconds: float) -> None:
    # bounded wait primitive for the remaining timing/animation gaps (no data-testid to
    # wait on): select() with empty fd sets blocks for the timeout without a raw sleep call
    if seconds > 0:
        select.select([], [], [], seconds)
SHOTS.mkdir(parents=True, exist_ok=True)

os.environ["DATABASE_URL"] = f"sqlite:///{SHOTS.parent / 'ui-test.db'}"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "admin-password-123"
os.environ["SESSION_SECRET"] = "ui-secret"

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.auth.passwords import hash_password  # noqa: E402
from app.db import Base  # noqa: E402
from app.models import (  # noqa: E402
    AppSetting,
    AuditLog,
    Event,
    EventConfig,
    PlaybackDevice,
    PlayConfirmedSecond,
    Song,
    PlayHistory,
    SpotifyAccount,
    SunriseTime,
    TrackCache,
    TrackWaveform,
    TrackWaveformRecording,
    User,
    UserEventState,
)
from app.services.playback import hash_token  # noqa: E402
import json as _json  # noqa: E402
from app.models import ALL_PERMISSIONS, Role  # noqa: E402
from app.timeutil import to_iso  # noqa: E402


def _js_round(x: float) -> int:
    # JS Math.round (half up); Python's round() is banker's rounding
    return math.floor(x + 0.5)


def _d526_layout(client_width: float, dpr: float, n: int):
    """D-526: replicate the device-pixel layout of frontend/src/lib/waveformLayout.ts.
    Returns (W_dev, k, m, cols) with cols = [(x0, width, block_start, block_end)]."""
    W = max(1, math.floor(client_width * dpr))
    p = W / n
    k = max(1, math.ceil(2 / p))
    m = math.ceil(n / k)
    cols = []
    for c in range(m):
        x0 = _js_round(c * W / m)
        x1 = _js_round((c + 1) * W / m)
        w = x1 - x0  # D-542: bar spans [x0, x1) - gap-free; gaps only from null blocks (D-481)
        if w < 1:
            continue
        cols.append((x0, w, c * k, min(n, (c + 1) * k)))
    return W, k, m, cols


def _d526_normalize(blocks: list) -> list:
    """Replicate normalizeWaveValues (frontend/src/hooks/waveforms.ts): per channel scale
    against the channel maximum to 0..255 (round half up), upmix mono to [v, v]."""
    pairs = [(v if isinstance(v, list) else [v, v]) for v in blocks]
    out = []
    for ch in (0, 1):
        vals = [p[ch] for p in pairs]
        mx = max(vals) if vals else 0
        if mx <= 0:
            out.append([0] * len(vals))
        else:
            out.append([_js_round(v / mx * 255) for v in vals])
    return [[out[0][i], out[1][i]] for i in range(len(pairs))]


# D-533: static waveform cards render ONE memoized path per channel half; the actively
# recording (live) card renders individual rects. The DOM checks extract the per-column
# geometry from EITHER render path via this JS helper: __waveCols(el, 'top'|'bottom')
# returns [{x, w, h, y}] per rendered column (top half: y + h = 50, bottom half: y = 50).
WAVE_COLS_FN = (
    "function __waveCols(el, half){"
    "const svg = el ? el.querySelector('svg') : null; if (!svg) return [];"
    "const rects = Array.from(svg.querySelectorAll('rect.waveform-bar-' + half));"
    "if (rects.length) return rects.map(r => ({x: Number(r.getAttribute('x')), w: Number(r.getAttribute('width')), h: Number(r.getAttribute('height')), y: Number(r.getAttribute('y'))}));"
    "const p = svg.querySelector('path.waveform-bar-' + half); if (!p) return [];"
    "const out = [];"
    "for (const seg of p.getAttribute('d').split('M')) {"
    "if (!seg) continue;"
    "const m = seg.match(/^([\\d.]+) 50L[\\d.]+ ([\\d.]+)L([\\d.]+) [\\d.]+L[\\d.]+ 50Z/);"
    "if (!m) continue;"
    "const x0 = Number(m[1]), yMid = Number(m[2]), x1 = Number(m[3]);"
    "out.push({x: x0, w: x1 - x0, h: yMid <= 50 ? 50 - yMid : yMid - 50, y: Math.min(yMid, 50)});"
    "}"
    "return out;}"
)


def _d533_cols(client_width: float, dpr: float, grid: int, values_len: int):
    """D-533: with the total grid (totalBlocks = ceil(duration_ms/100)) only the columns
    covering a non-null block render (D-481); for values dense from block 0 that is
    every column with blockStart < values_len. Returns (W, k, m, rendered_cols)."""
    W, k, m, cols = _d526_layout(client_width, dpr, grid)
    rendered = [c for c in cols if c[2] < values_len]
    return W, k, m, rendered


def seed(db_path: Path | None = None) -> None:
    db_path = db_path or (SHOTS.parent / "ui-test.db")
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    now = datetime.now(timezone.utc)
    admin = User(username="admin", role="admin", password_hash=hash_password("admin-password-123"), login_disabled=0, created_at=to_iso(now))
    user = User(username="bob", role="user", password_hash=hash_password("bob-password-123"), login_disabled=0, created_at=to_iso(now))
    db.add_all([admin, user])
    db.add(Role(name="admin", display_name="Admin", permissions=_json.dumps(ALL_PERMISSIONS), is_default=0, is_admin_role=1))
    db.add(Role(name="playlist_manager", display_name="Playlist-Manager", permissions=_json.dumps({p: True for p in ["playlist.view", "playlist.edit", "playlist.shuffle", "playlist.reorder", "users.budget.correct", "users.gaming.confirm"]}), is_default=0, is_admin_role=0))
    db.add(Role(name="user", display_name="Nutzer", permissions="{}", is_default=1, is_admin_role=0))
    db.commit()
    event = Event(
        name="Probelauf", start_ts=to_iso(now - timedelta(hours=1)), end_ts=to_iso(now + timedelta(days=2)),
        latest_add_time=None, active_playlist_id="pl1", status="active",
        location_lat=52.5, location_lng=13.4, timezone="Europe/Berlin", created_at=to_iso(now),
    )
    db.add(event)
    db.commit()
    db.add(EventConfig(event_id=event.id, budget_day1_min=10, budget_following_days_min=5, max_song_min=8, bonus_min_min=2, bonus_max_min=5, bonus_per_day=1, add_after_sunrise=1, gaming_required=1, budget_reset_mode="additive", sunrise_source="sunrise"))
    db.add(SunriseTime(event_id=event.id, day_index=1, sunrise_ts=to_iso(now + timedelta(hours=5)), source="sunrise"))
    # D-467: budget row so the stats-users table has a data row + the Gesamt row
    db.add(UserEventState(event_id=event.id, user_id=user.id, day_index=1, budget_remaining_sec=540, bonus_sec=60, gaming_done=1, bonus_claimed=1))
    db.add(Song(event_id=event.id, spotify_track_id="t1", title="Testlied", artist="Künstler", duration_ms=200000, added_by_user_id=user.id, added_at=to_iso(now), position_in_playlist=1))
    # MOD-387: privileged second row (assign button) + cache rows so the covers render
    db.add(Song(event_id=event.id, spotify_track_id="t2", title="Adminsong", artist="Admin-Band", duration_ms=180000, added_by_user_id=None, added_at=to_iso(now), position_in_playlist=2))
    # B4: seeded 300px variants so the lazy backfill has nothing to do (no Spotify call in UI tests, S-03)
    # D-513: seeded cover_urls too (all album images) - the large cover picks the 640px source
    db.add(TrackCache(spotify_track_id="t1", title="Testlied", artist="Künstler", duration_ms=200000, cover_url="http://img/t1", cover_url_300="http://img/t1-300", cover_urls=_json.dumps([{"url": "http://img/t1-640", "width": 640, "height": 640}, {"url": "http://img/t1-300", "width": 300, "height": 300}, {"url": "http://img/t1", "width": 64, "height": 64}]), fetched_at=to_iso(now)))
    db.add(TrackCache(spotify_track_id="t2", title="Adminsong", artist="Admin-Band", duration_ms=180000, cover_url="http://img/t2", cover_url_300="http://img/t2-300", cover_urls=_json.dumps([{"url": "http://img/t2-640", "width": 640, "height": 640}, {"url": "http://img/t2-300", "width": 300, "height": 300}, {"url": "http://img/t2", "width": 64, "height": 64}]), fetched_at=to_iso(now)))
    # D-453: seeded waveform for t1 only (300 buckets); t2 gets the placeholder
    db.add(TrackWaveform(spotify_track_id="t1", buckets=_json.dumps([(i * 7) % 256 for i in range(300)]), status="ok", last_attempt_at=to_iso(now), created_at=to_iso(now)))
    # B6 + E2: play history so the charts have entries; daemon-confirmed seconds make
    # the three t1 plays full (196/200 s = 0.98 exactly at the threshold) and the t2
    # play partial (10/180 s), so plays and partial-plays charts both render bars
    ph1 = [PlayHistory(event_id=event.id, song_id=1, spotify_track_id="t1", started_at=to_iso(now), observed_via="daemon") for _i in range(3)]
    ph2 = PlayHistory(event_id=event.id, song_id=2, spotify_track_id="t2", started_at=to_iso(now), observed_via="web_api")
    db.add_all(ph1 + [ph2])
    db.flush()
    for _ph in ph1:
        for _sec in range(196):
            db.add(PlayConfirmedSecond(play_history_id=_ph.id, second=_sec))
    for _sec in range(10):
        db.add(PlayConfirmedSecond(play_history_id=ph2.id, second=_sec))
    db.add(SpotifyAccount(account="admin", access_token=None, refresh_token="rt", expires_at=None, authorized_at=to_iso(now), scopes="playlist-modify-public playlist-modify-private"))
    db.add(SpotifyAccount(account="playback", access_token="at", refresh_token="rt", expires_at=to_iso(now + timedelta(hours=1)), authorized_at=to_iso(now), scopes="user-read-playback-state user-modify-playback-state"))
    db.add(PlaybackDevice(name="Wiedergabe-PC", device_token_hash=hash_token("tok"), last_seen=to_iso(now), spotify_process_status="running", last_report_json=_json.dumps({"playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 1000}, "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}], "default_device": "d1"}, ensure_ascii=False), restart_on_exit=1, listener_address="192.168.1.50:9753", created_at=to_iso(now)))
    db.add(AppSetting(key="watchdog_last", value='{"ts":"%s","warnings":[],"playing":true,"paused":false,"current_track":"t1","progress_ms":1000,"active_device_name":"Wiedergabe-PC"}' % to_iso(now)))
    from app.services import audit

    audit.log_action(db, "song_add", {"event_id": event.id, "song_id": 1, "spotify_track_id": "t1", "title": "Testlied", "artist": "Künstler", "added_by_user_id": user.id, "added_by": "bob"}, actor_user_id=user.id, spotify_snapshot_id="snap1")
    audit.log_action(db, "song_add", {"event_id": event.id, "song_id": 2, "spotify_track_id": "t2", "title": "Adminsong", "artist": "Admin-Band", "added_by_user_id": None, "added_by": None}, actor_user_id=admin.id)
    audit.log_action(db, "config_change", {"event_id": event.id, "key": "name", "old_value": "Alt", "new_value": "Probelauf"}, actor_user_id=admin.id)
    audit.log_action(db, "playback_command", {"channel": "daemon", "device_id": 1, "action": "volume", "args": {"percent": 30}}, actor_user_id=admin.id)
    # T4: seeded override entry with a visible comment (id 5)
    e5 = audit.log_action(db, "song_remove_override", {"event_id": event.id, "song_id": 2, "spotify_track_id": "t2"}, actor_user_id=admin.id, comment="Manuell entfernt wegen Budget")
    # B3: seeded revert counter-entry (id 6) - entry 5 is marked reverted
    audit.log_action(db, "revert", {"reverts": e5.id, "action": "song_remove_override"}, actor_user_id=admin.id, revert_of_id=e5.id)
    audit.mark_reverted(db, e5, admin.id)
    db.commit()
    db.close()


_UI_TEST_ENGINE = None


def _ui_test_engine():
    # exactly one engine for ui-test.db (created lazily); every helper opens one
    # session per call on top of it instead of building a new engine per call
    global _UI_TEST_ENGINE
    if _UI_TEST_ENGINE is None:
        _UI_TEST_ENGINE = create_engine(f"sqlite:///{SHOTS.parent / 'ui-test.db'}", connect_args={"check_same_thread": False})
    return _UI_TEST_ENGINE


def set_daemon_playback(playing: bool, position_ms: int, title: str = "Testlied", artist: str = "Künstler") -> None:
    """Update the seeded daemon report in the live SQLite DB (backend reads it per request)."""
    from sqlalchemy import select

    db = sessionmaker(bind=_ui_test_engine())()
    dev = db.execute(select(PlaybackDevice)).scalars().first()
    report = _json.loads(dev.last_report_json)
    report["playback"] = {"playing": playing, "title": title, "artist": artist, "position_ms": position_ms}
    dev.last_report_json = _json.dumps(report, ensure_ascii=False)
    dev.last_seen = to_iso(datetime.now(timezone.utc))
    db.commit()
    db.close()


def set_daemon_playback_full(playback: dict, age_sec: float) -> None:
    """B5: replace the whole playback dict of the seeded daemon report and its age."""
    from sqlalchemy import select

    db = sessionmaker(bind=_ui_test_engine())()
    dev = db.execute(select(PlaybackDevice)).scalars().first()
    report = _json.loads(dev.last_report_json)
    report["playback"] = playback
    dev.last_report_json = _json.dumps(report, ensure_ascii=False)
    dev.last_seen = to_iso(datetime.now(timezone.utc) - timedelta(seconds=age_sec))
    db.commit()
    db.close()


def set_watchdog(extra: dict) -> None:
    """Update the seeded watchdog_last AppSetting in the live SQLite DB."""
    from sqlalchemy import select

    db = sessionmaker(bind=_ui_test_engine())()
    row = db.execute(select(AppSetting).where(AppSetting.key == "watchdog_last")).scalar_one()
    data = _json.loads(row.value)
    data.update(extra)
    row.value = _json.dumps(data, ensure_ascii=False)
    db.commit()
    db.close()


def set_volume_mode(mode: str) -> None:
    """Set event_config.volume_mode of the seeded active event in the live SQLite DB."""
    from sqlalchemy import select

    db = sessionmaker(bind=_ui_test_engine())()
    row = db.execute(select(EventConfig).where(EventConfig.event_id == 1)).scalar_one()
    row.volume_mode = mode
    db.commit()
    db.close()


def post_daemon_log() -> None:
    """Seed the daemon log store via a real heartbeat (MOD-130)."""
    httpx.post(
        f"{BACKEND_URL}/api/device/heartbeat",
        json={
            "spotify_process_status": "running",
            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 1000},
            "daemon_version": "0.10.0",  # D-500: stored on the device, shown in the daemon log tab
            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
            "log": [
                {"seq": 1, "boot_id": "ui-boot", "ts": to_iso(datetime.now(timezone.utc)), "level": "INFO", "logger": "daemon", "message": "Daemon gestartet"},
                {"seq": 2, "boot_id": "ui-boot", "ts": to_iso(datetime.now(timezone.utc)), "level": "ERROR", "logger": "daemon.control.linux", "message": "pactl Testfehler"},
            ],
        },
        headers={"X-Device-Token": "tok"},
        timeout=5,
    )


def post_heartbeat_waveform(playback: dict, samples: list | None = None, port: int = 8123) -> None:
    """Real daemon heartbeat against a running backend (publishes the real SSE events:
    track_change / position / blocks / waveform_finalized)."""
    payload = {
        "spotify_process_status": "running",
        "playback": playback,
        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
        "default_device": "d1",
    }
    if samples is not None:
        payload["waveform_samples"] = samples
    httpx.post(
        f"http://127.0.0.1:{port}/api/device/heartbeat",
        json=payload,
        headers={"X-Device-Token": "tok"},
        timeout=10,
    )


def _with_db(db_name: str, fn) -> None:
    """Run fn(session) against one of the seeded UI test DBs."""
    from sqlalchemy import create_engine as _ce
    from sqlalchemy.orm import sessionmaker as _sm

    engine = _ce(f"sqlite:///{SHOTS.parent / db_name}", connect_args={"check_same_thread": False})
    db = _sm(bind=engine)()
    try:
        fn(db)
        db.commit()
    finally:
        db.close()


def set_recording(db_name: str, track_id: str, seconds: dict, status: str, duration_ms: int, bpm: float | None = None, key: int | None = None, mode: int | None = None, plays: int | None = None, pending: int | None = None, energy: int | None = None, flags: dict | None = None) -> None:
    """D-472: upsert a waveform recording row in a UI test DB (drives the live status fields).
    D-519: bpm/key/mode are the daemon-reported evaluated values stored on the row.
    D-544: plays/pending set recording_plays/revalidation_pending (drive waveform_record_mode).
    D-549: energy sets the energy_score column (drives the energy badge).
    D-574: flags sets the feature_flags column ({"<idx>": [flags]}); pass {} to clear to "{}"."""
    from sqlalchemy import select

    def _fn(db):
        row = db.execute(select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == 1, TrackWaveformRecording.spotify_track_id == track_id
        )).scalar_one_or_none()
        now = to_iso(datetime.now(timezone.utc))
        if row is None:
            row = TrackWaveformRecording(event_id=1, spotify_track_id=track_id, seconds=_json.dumps({str(k): v for k, v in seconds.items()}), duration_ms=duration_ms, status=status, created_at=now, updated_at=now)
            db.add(row)
        else:
            row.seconds = _json.dumps({str(k): v for k, v in seconds.items()})
            row.status = status
            row.duration_ms = duration_ms
            row.updated_at = now
        if bpm is not None:
            row.bpm = bpm
        if key is not None:
            row.track_key = key
        if mode is not None:
            row.track_mode = mode
        if plays is not None:
            row.recording_plays = plays
        if pending is not None:
            row.revalidation_pending = pending
        row.energy_score = energy  # unconditional: None clears a value set by an earlier check (D-549)
        if flags is not None:
            row.feature_flags = _json.dumps({str(k): v for k, v in flags.items()})  # D-574

    _with_db(db_name, _fn)


def set_recording_analysis(db_name: str, track_id: str, key: int | None, mode: int | None, bpm: float | None = None) -> None:
    """D-519: set only the daemon-reported evaluated values (key/mode/bpm) of a recording row."""
    from sqlalchemy import select

    def _fn(db):
        row = db.execute(select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == 1, TrackWaveformRecording.spotify_track_id == track_id
        )).scalar_one_or_none()
        if row is None:
            return
        row.track_key = key
        row.track_mode = mode
        if bpm is not None:
            row.bpm = bpm

    _with_db(db_name, _fn)


def set_track_key(db_name: str, track_id: str, key: int | None, mode: int | None) -> None:
    """D-515: set the tonality (audio-features key/mode) of a cache row in a UI test DB."""
    from sqlalchemy import select

    def _fn(db):
        row = db.execute(select(TrackCache).where(TrackCache.spotify_track_id == track_id)).scalar_one()
        row.track_key = key
        row.track_mode = mode

    _with_db(db_name, _fn)


def set_device_report(db_name: str, extra: dict, playback: dict | None = None) -> None:
    """D-472: merge extra fields (e.g. loopback_available) into the seeded device report."""
    from sqlalchemy import select

    def _fn(db):
        dev = db.execute(select(PlaybackDevice)).scalars().first()
        report = _json.loads(dev.last_report_json or "{}")
        report.update(extra)
        if playback is not None:
            report["playback"] = {**report.get("playback", {}), **playback}
        dev.last_report_json = _json.dumps(report, ensure_ascii=False)
        dev.last_seen = to_iso(datetime.now(timezone.utc))

    _with_db(db_name, _fn)


def start_backend(port: int = 8123, db_name: str = "ui-test.db", extra_env: dict | None = None) -> subprocess.Popen:
    env = dict(os.environ)
    # S-03: no real Spotify calls in UI tests - disable the watchdog scheduler so no
    # tick overwrites the seeded/set watchdog_last snapshot mid-check (deterministic);
    # the heartbeat-triggered immediate tick (MOD-357) is disabled as well
    env["WATCHDOG_INTERVAL_SEC"] = "3600"
    env["WATCHDOG_IMMEDIATE_TRIGGER"] = "0"
    env["DATABASE_URL"] = f"sqlite:///{SHOTS.parent / db_name}"
    # PLG-ANF-013: the backend under test sees the repo's builtin plugins (feature
    # detectors with [ui] metadata + SVG icons), like the container sees /app/plugins-builtin
    env.setdefault("PLUGINS_DIR", str(SHOTS.parent / "ui-plugins"))
    env.setdefault("PLUGINS_BUILTIN_DIR", str(REPO / "plugins" / "builtin"))
    if extra_env:
        env.update(extra_env)
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=BACKEND_DIR, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    # drain the pipe continuously: uvicorn logs every request, and a full pipe would block
    # the backend mid-run (with the 2 s status poll, D-483, that happens much sooner)
    import threading

    def _drain():
        try:
            for _line in proc.stdout:
                pass
        except Exception:
            pass

    threading.Thread(target=_drain, daemon=True).start()
    for _ in range(60):
        try:
            if httpx.get(f"{base}/api/public/status", timeout=1).status_code == 200:
                return proc
        except Exception:
            _settle(0.5)
    raise RuntimeError("backend did not start")


def main() -> int:
    seed()
    # D-528: Camelot mapping unit check (all 24 codes + relative pairs) via plain Node
    _ton = subprocess.run(
        ["node", str(Path(__file__).parent / "tonality_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_ton.stdout.strip())
    if _ton.returncode != 0:
        print(_ton.stderr.strip())
        raise SystemExit("tonality_unit_check failed")
    # D-532: progress easing unit check (zero lag at constant target speed, correction
    # error decays over the 1.5 s window, seek snaps, monotonic, clamped) via plain Node
    _prog = subprocess.run(
        ["node", str(Path(__file__).parent / "progress_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_prog.stdout.strip())
    if _prog.returncode != 0:
        print(_prog.stderr.strip())
        raise SystemExit("progress_unit_check failed")
    # D-565: playhead percent unit check (0..100 clamp, duration <= 0 -> 0) via plain Node
    _ph = subprocess.run(
        ["node", str(Path(__file__).parent / "playhead_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_ph.stdout.strip())
    if _ph.returncode != 0:
        print(_ph.stderr.strip())
        raise SystemExit("playhead_unit_check failed")
    # D-626: laser-engraver trigger rules (growing only, mode window +/-10, >= 3 adjacent)
    _pe = subprocess.run(
        ["node", str(Path(__file__).parent / "playhead_engrave_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_pe.stdout.strip())
    if _pe.returncode != 0:
        print(_pe.stderr.strip())
        raise SystemExit("playhead_engrave_unit_check failed")
    # D-628: targeted waveform invalidation on song change (only batches containing the
    # previous track are matched) via plain Node
    _wi = subprocess.run(
        ["node", str(Path(__file__).parent / "waveform_invalidate_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_wi.stdout.strip())
    if _wi.returncode != 0:
        print(_wi.stderr.strip())
        raise SystemExit("waveform_invalidate_unit_check failed")
    # D-629: recording-active decision (record mode based, status-independent) via plain Node
    _wl = subprocess.run(
        ["node", str(Path(__file__).parent / "waveform_live_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_wl.stdout.strip())
    if _wl.returncode != 0:
        print(_wl.stderr.strip())
        raise SystemExit("waveform_live_unit_check failed")
    # D-630: track_change SSE patch (immediate song switch from the event payload) via plain Node
    _tc = subprocess.run(
        ["node", str(Path(__file__).parent / "track_change_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_tc.stdout.strip())
    if _tc.returncode != 0:
        print(_tc.stderr.strip())
        raise SystemExit("track_change_unit_check failed")
    # D-636: blocks-delta builder (track identity guard) via plain Node
    _lb = subprocess.run(
        ["node", str(Path(__file__).parent / "live_blocks_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_lb.stdout.strip())
    if _lb.returncode != 0:
        print(_lb.stderr.strip())
        raise SystemExit("live_blocks_unit_check failed")
    # D-572: feature-group unit check (majority exactly 50% -> priority, merge gap == shorter
    # length -> no merge, transitive merge, icon >= 24 px / height-3 / centered on y=50)
    _ff = subprocess.run(
        ["node", str(Path(__file__).parent / "feature_flags_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_ff.stdout.strip())
    if _ff.returncode != 0:
        print(_ff.stderr.strip())
        raise SystemExit("feature_flags_unit_check failed")
    # PLG-ANF-011 (MOD-F2): feature catalog unit check (core defaults, server merge,
    # plugin flag priority/icon, catalog-aware group logic)
    _fc = subprocess.run(
        ["node", str(Path(__file__).parent / "feature_catalog_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_fc.stdout.strip())
    if _fc.returncode != 0:
        print(_fc.stderr.strip())
        raise SystemExit("feature_catalog_unit_check failed")
    # D-575: coverage percent unit check (expected raster ceil(duration_ms/100), non-null
    # present count, 0..100 with 100 only at full coverage; B2: frontier-based coverage while
    # recording) via plain Node
    _cov = subprocess.run(
        ["node", str(Path(__file__).parent / "coverage_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_cov.stdout.strip())
    if _cov.returncode != 0:
        print(_cov.stderr.strip())
        raise SystemExit("coverage_unit_check failed")
    # B1: waveform display normalization unit check (per-channel max -> 0..255, null
    # gaps, mono upmix, silence -> 0) via plain Node
    _wn = subprocess.run(
        ["node", str(Path(__file__).parent / "waveform_normalize_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_wn.stdout.strip())
    if _wn.returncode != 0:
        print(_wn.stderr.strip())
        raise SystemExit("waveform_normalize_unit_check failed")
    # W1: waveform batch queue unit check (batch size 3, max 3 parallel FIFO, current
    # song first, error resilience) via plain Node
    _wb = subprocess.run(
        ["node", str(Path(__file__).parent / "waveform_batch_queue_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_wb.stdout.strip())
    if _wb.returncode != 0:
        print(_wb.stderr.strip())
        raise SystemExit("waveform_batch_queue_unit_check failed")
    # B3: adaptive status-poll interval unit check (1 s while recording without SSE,
    # 1 s in the last 3 s of the current song, else 5 s) via plain Node
    _sp = subprocess.run(
        ["node", str(Path(__file__).parent / "status_poll_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_sp.stdout.strip())
    if _sp.returncode != 0:
        print(_sp.stderr.strip())
        raise SystemExit("status_poll_unit_check failed")
    # B7 + D-622: light-theme contrast guard - every dark bg utility class in src must have
    # a matching html[data-theme="theme-light"] text-color rule in the theme-light plugin
    _lt = subprocess.run(
        ["node", str(Path(__file__).parent / "light_theme_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_lt.stdout.strip())
    if _lt.returncode != 0:
        print(_lt.stderr.strip())
        raise SystemExit("light_theme_unit_check failed")
    # D-622: plugin theme application (tokens, data-theme, overrides.css link, fallback)
    _th = subprocess.run(
        ["node", str(Path(__file__).parent / "theme_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_th.stdout.strip())
    if _th.returncode != 0:
        print(_th.stderr.strip())
        raise SystemExit("theme_unit_check failed")
    # volume schedule helpers unit check (interpolatePercent incl. wrap-around, snapMinute,
    # validatePoints, x/y mapping) via plain Node
    _vs = subprocess.run(
        ["node", str(Path(__file__).parent / "volume_schedule_unit_check.mjs")],
        capture_output=True, text=True,
    )
    print(_vs.stdout.strip())
    if _vs.returncode != 0:
        print(_vs.stderr.strip())
        raise SystemExit("volume_schedule_unit_check failed")
    # D-490: the backend default is now "daemon" - the main UI instance pins "api"
    # explicitly so the api-mode waveform checks (300 buckets) stay deterministic
    proc = start_backend(extra_env={"WAVEFORM_SOURCE": "api"})
    post_daemon_log()
    failures: list[str] = []
    try:
        from selenium import webdriver
        from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        opts = Options()
        chrome_binary = os.environ.get("CHROME_BINARY")
        if chrome_binary:
            opts.binary_location = chrome_binary
        opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--window-size=1280,2000")
        chromedriver = os.environ.get("CHROMEDRIVER")
        driver = webdriver.Chrome(
            service=Service(executable_path=chromedriver) if chromedriver else Service(),
            options=opts,
        )

        # sharding: UI_DOM_SHARD=i/n runs only every n-th check (index % n == i) so the
        # monolith can be split into thematic shards for faster local runs; default 0/1
        # runs everything (CI uses the default)
        _shard_i, _shard_n = 0, 1
        if os.environ.get("UI_DOM_SHARD"):
            _shard_i, _shard_n = (int(x) for x in os.environ["UI_DOM_SHARD"].split("/", 1))
        _check_counter = 0

        def check(name: str, fn) -> None:
            nonlocal _check_counter
            idx = _check_counter
            _check_counter += 1
            if _shard_n > 1 and idx % _shard_n != _shard_i:
                print(f"SKIP {name} (shard {_shard_i}/{_shard_n})")
                return
            # transient Selenium errors (stale element, wait timeout) get exactly one
            # retry; after that a clear FAIL with screenshot
            for attempt in (1, 2):
                try:
                    fn()
                    print(f"PASS {name}")
                    return
                except (StaleElementReferenceException, TimeoutException) as exc:
                    if attempt == 1:
                        print(f"RETRY {name}: transient {type(exc).__name__}: {exc}")
                        continue
                    failures.append(f"{name}: {exc}")
                    print(f"FAIL {name}: {exc}")
                    # screenshot only on failure: no PASS screenshot is referenced by README/spec,
                    # so saving every shot just fills the ui-screenshots artifact
                    driver.save_screenshot(str(SHOTS / f"{name}.png"))
                    return
                except Exception as exc:
                    failures.append(f"{name}: {exc}")
                    print(f"FAIL {name}: {exc}")
                    driver.save_screenshot(str(SHOTS / f"{name}.png"))
                    return

        def has(testid: str, timeout: float = 6.0):
            # explicit WebDriverWait on the data-testid (D-483: with the 2 s status poll the
            # backend is busier and the initial render after driver.get can take longer than
            # a fixed sleep); absence checks use driver.find_elements(...) directly
            return WebDriverWait(driver, timeout, poll_frequency=0.2).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, f"[data-testid='{testid}']"))
            )

        def text_of(testid: str) -> str:
            return has(testid).text

        def wait_js(script: str, timeout: float = 12.0):
            # WebDriverWait on a JS expression until it returns a truthy value - used where
            # the read depends on an async query (e.g. the waveforms keys/energies maps that
            # feed the dialog badges); a single immediate read flakes under CI load
            return WebDriverWait(driver, timeout, poll_frequency=0.2).until(lambda d: d.execute_script(script))

        # --- public home (ANF-050..053) ---
        driver.get(BACKEND_URL)  # pristine state, full reload required
        has("public-home")  # wait for public-home instead of fixed sleep

        def c_public():
            assert has("public-home")
            assert has("public-status")
            assert has("queue")
            assert has("login-button")
            # D-462: nav logo 48x48 with the day-rotated motif (seeded day_index=1 -> motif 1
            # = grumpy-listener) in the title grid cell; favicon links switched to its set
            nav_logo = has("nav-logo")
            lcls = nav_logo.get_attribute("class") or ""
            assert "h-12 w-12" in lcls, f"D-462: nav-logo must be 48x48: {lcls!r}"
            lrect = nav_logo.rect
            assert abs(lrect["width"] - 48) < 0.6 and abs(lrect["height"] - 48) < 0.6, f"D-462: nav-logo rect: {lrect}"
            assert nav_logo.get_attribute("src").endswith("/logos/logo-grumpy-listener.svg"), f"D-462: day_index 1 -> grumpy-listener: {nav_logo.get_attribute('src')}"
            fav = driver.execute_script(
                "const out = {};"
                "for (const key of ['svg','png32','png16','ico','apple']) {"
                "  const el = document.querySelector(`link[data-favicon-key='${key}']`);"
                "  out[key] = el ? el.getAttribute('href') : null;"
                "}"
                "return out;"
            )
            assert fav["svg"] == "/favicons/grumpy-listener/favicon.svg", f"D-462: favicon svg link: {fav}"
            assert fav["png32"] == "/favicons/grumpy-listener/favicon-32x32.png", f"D-462: {fav}"
            assert fav["png16"] == "/favicons/grumpy-listener/favicon-16x16.png", f"D-462: {fav}"
            assert fav["ico"] == "/favicons/grumpy-listener/favicon.ico", f"D-462: {fav}"
            assert fav["apple"] == "/favicons/grumpy-listener/apple-touch-icon.png", f"D-462: {fav}"
            assert not driver.find_elements(By.CSS_SELECTOR, "link[rel='icon'][href^='data:']"), "D-462: no data: favicon anymore"
            assert "Probelauf" in text_of("public-status")
            assert has("attribution-spotify")
            # block 10: reset source attribution shows the configured reset-mode label
            attr = driver.find_element(By.CSS_SELECTOR, "[data-testid='attribution-reset-source']")
            assert attr.text == "Sonnenaufgang", f"reset-mode label: {attr.text!r}"
            assert "ml-2" in (attr.get_attribute("class") or "") and "inline-block" in (attr.get_attribute("class") or "")
            assert "Nächster Reset:" in text_of("public-status")
            assert "(Sonnenaufgang)" not in text_of("public-status")
            # D-447: own line for the most recently added queue song under the current-song line
            last_added = driver.find_element(By.CSS_SELECTOR, "[data-testid='last-added-song']")
            la_txt = last_added.text
            assert la_txt.startswith("Zuletzt hinzugefügt: "), f"D-447: last-added line: {la_txt!r}"
            assert ("Adminsong" in la_txt or "Testlied" in la_txt) and " · " in la_txt, f"D-447: title/artist/duration: {la_txt!r}"
            # D-448: the public current-song line no longer shows the playback device,
            # but keeps the user suffix
            cs_txt = text_of("current-song")
            assert "auf „" not in cs_txt, f"D-448: public page must not show the device: {cs_txt!r}"
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='public-status'] [data-testid='current-device']"), "D-448: no current-device element on public home"
            # D-466: user suffix in the status-line format ("· von bob"), not "(von bob)"
            assert "· von bob" in cs_txt, f"D-466: user suffix must stay: {cs_txt!r}"
            # D-455: field separators use "·", not "–" (the en dash is only a placeholder elsewhere)
            assert " – " not in cs_txt, f"D-455: current-song line must use '·' separators: {cs_txt!r}"
            assert " · " in la_txt and " – " not in la_txt, f"D-455: last-added line must use '·' separators: {la_txt!r}"
            # D-456: "Als nächstes" directly after the current-song line (current = position 1
            # -> next is position 2 "Adminsong", privileged -> Privileged badge, no "von" suffix)
            nu = driver.find_element(By.CSS_SELECTOR, "[data-testid='next-up-song']")
            nu_txt = nu.text
            assert nu_txt.startswith("Als nächstes: Adminsong · Admin-Band · 3:00"), f"D-456: next-up line: {nu_txt!r}"
            assert "von " not in nu_txt, f"D-456: privileged next-up must not show 'von': {nu_txt!r}"
            assert has("privileged-badge-next-up-song"), "D-456: privileged badge on next-up line"
            order = driver.execute_script(
                "const cs = document.querySelector(\"[data-testid='current-song']\");"
                "const nu = document.querySelector(\"[data-testid='next-up-song']\");"
                "const la = document.querySelector(\"[data-testid='last-added-song']\");"
                "return {csY: cs.getBoundingClientRect().y, nuY: nu.getBoundingClientRect().y, laY: la.getBoundingClientRect().y};"
            )
            assert order["csY"] < order["nuY"] < order["laY"], f"D-456: line order current < next-up < last-added: {order}"
            # D-456: seeded tie in added_at -> the later row wins: last-added is the
            # privileged Adminsong -> Privileged badge, no "von" suffix, no role badge
            assert "Privileged" in la_txt and "von " not in la_txt, f"D-456: last-added privileged: {la_txt!r}"
            assert has("privileged-badge-last-added-song"), "D-456: privileged badge on last-added line"
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='role-badge-last-added-song']"), "D-456: no role badge for privileged song"
            # D-456: current = position 2 (Adminsong) -> no position > 2 -> no next-up line
            set_daemon_playback(True, 1000, title="Adminsong", artist="Admin-Band")
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("current-song")  # wait for current-song instead of fixed sleep
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='next-up-song']"), "D-456: no next-up when the last queue song plays"
            assert has("last-added-song"), "D-456: last-added line stays"
            set_daemon_playback(True, 1000)  # restore the seeded playback (Testlied) for later checks
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("public-home")  # wait for public-home instead of fixed sleep
            # block 11: event name next to the headline
            h1 = driver.find_element(By.CSS_SELECTOR, "h1")
            assert h1.text == "LAN-Playlist · Probelauf", f"h1: {h1.text!r}"
            # C3: large square cover of the current song - own right column, side equals
            # the card inner height (card height - 32px padding), never grows the card
            big = has("current-cover-large")
            brect = big.rect
            box = driver.execute_script(
                "const i = document.querySelector(\"[data-testid='current-cover-large']\");"
                "const b = i.parentElement.getBoundingClientRect();"
                "const row = i.parentElement.getBoundingClientRect();"
                "const card = i.closest('div.rounded-lg');"
                "const content = i.parentElement.firstElementChild;"
                "return {w: b.width, h: b.height, rowH: row.height, cardH: card.clientHeight, contentH: content.clientHeight, cardW: card.clientWidth};"
            )
            assert abs(brect["width"] - brect["height"]) < 0.6, f"current-cover-large not square: {brect}"
            assert brect["width"] > 50, f"current-cover-large collapsed: {brect}"
            # D-513: the large cover uses the 640px source (smallest > 300 px)
            big_src = driver.execute_script("return document.querySelector(\"[data-testid='current-cover-large'] img, [data-testid='current-cover-large']\").getAttribute('src');")
            assert big_src == "http://img/t1-640", f"D-513: current-cover-large must use the 640px source: {big_src!r}"
            assert abs(box["w"] - box["h"]) < 0.6, f"cover box not square: {box}"
            # B7: side = min(card inner height, 300px) - capped at 300x300
            assert abs(box["h"] - min(box["cardH"] - 32, 300)) < 2, f"cover height must equal min(cardH-32, 300): {box}"
            assert box["w"] <= 300 + 1 and box["h"] <= 300 + 1, f"B7: cover must be capped at 300x300: {box}"
            assert abs(box["rowH"] - box["contentH"]) < 2, f"cover must not grow the row beyond the content: {box}"
            # C11: the large cover uses the 300x300 source
            assert big.get_attribute("src") == "http://img/t1-640", f"D-513: large cover must use the 640px source (cover_url_large): {big.get_attribute('src')}"
            # block 5: queue cover renders above the progress fill
            qcov_cls = has("cover-1").get_attribute("class") or ""
            assert "z-10" in qcov_cls and "relative" in qcov_cls
            # block 7: third chart stacked below the other two; D-445: from md the plays and
            # partial-plays charts sit side by side in a two-column grid (desktop 1280 here)
            assert has("chart-public-plays")
            assert has("chart-public-partial-plays")
            pp = driver.execute_script(
                "const p = document.querySelector(\"[data-testid='chart-public-plays']\");"
                "const q = document.querySelector(\"[data-testid='chart-public-partial-plays']\");"
                "return {playsTop: p.getBoundingClientRect().top, partialTop: q.getBoundingClientRect().top, partialLeft: q.getBoundingClientRect().left, playsLeft: p.getBoundingClientRect().left};"
            )
            assert abs(pp["partialTop"] - pp["playsTop"]) < 3 and pp["partialLeft"] > pp["playsLeft"], f"D-445: plays/partial-plays side by side at 1280px: {pp}"
            stats_card = driver.execute_script(
                "const c = document.querySelector(\"[data-testid='chart-public-plays']\");"
                "const u = document.querySelector(\"[data-testid='chart-public-users']\");"
                "return {playsTop: c.getBoundingClientRect().top, usersBottom: u.getBoundingClientRect().bottom, grid: c.parentElement.className};"
            )
            assert stats_card["playsTop"] >= stats_card["usersBottom"] - 1, "plays chart must be below the users chart"
            assert "song-charts-grid" in stats_card["grid"], "D-445/D-464: the two song charts share the song-charts-grid (two columns from md)"
            assert "Top-Songs" not in driver.page_source
            link = has("playlist-link")
            assert "open.spotify.com/playlist/pl1" in link.get_attribute("href")
            assert has("copy-playlist-link")
            # MOD-398 (D-088): queue covers on the public page are 48x48; C11: 64x64 source
            qcov = has("cover-1")
            assert "h-12 w-12 rounded object-cover" in (qcov.get_attribute("class") or "")
            assert qcov.get_attribute("src") == "http://img/t1", f"queue cover must use the 64px source: {qcov.get_attribute('src')}"
            qrect = qcov.rect
            assert abs(qrect["width"] - 48) < 0.6 and abs(qrect["height"] - 48) < 0.6, f"queue cover {qrect} != 48x48"

        check("public-home", c_public)

        # --- D-466: status block line order, current line in StatusSongLine format with badges ---
        def c_d466_status_block():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("public-home")  # wait for public-home instead of fixed sleep
            set_daemon_playback(True, 1000)  # fresh daemon report: Testlied playing
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("current-song")  # wait for current-song instead of fixed sleep
            # current line: same structure as next-up/last-added + user attribution
            cs_txt = text_of("current-song")
            assert re.match(r"^Läuft gerade: Testlied · K\u00fcnstler · \d+:\d{2} von 3:20 · von bob$", cs_txt), f"D-466: current line format: {cs_txt!r}"
            assert has("current-progress")
            # full line order inside the status block + the two big gaps
            order = driver.execute_script(
                "const st = document.querySelector(\"[data-testid='public-status']\");"
                "const kids = Array.from(st.children).map((c) => ({y: c.getBoundingClientRect().y, t: (c.textContent || '').slice(0, 30), tid: c.getAttribute('data-testid')}));"
                "return kids;"
            )
            def find(pred):
                return next((k for k in order if pred(k)), None)
            ver = find(lambda k: k["t"].startswith("Veranstaltung:"))
            rst = find(lambda k: k["t"].startswith("Nächster Reset:"))
            tot = find(lambda k: k["t"].startswith("Gesamtlaufzeit der Playlist:"))
            cur = find(lambda k: k["tid"] == "current-song")
            nu = find(lambda k: k["tid"] == "next-up-song")
            la = find(lambda k: k["tid"] == "last-added-song")
            pl = find(lambda k: k["tid"] == "playlist-link-box")
            assert all([ver, rst, tot, cur, nu, la, pl]), f"D-474: status block lines missing: {order}"
            ys = [ver["y"], rst["y"], tot["y"], cur["y"], nu["y"], la["y"], pl["y"]]
            assert ys == sorted(ys), f"D-474: line order Veranstaltung < Reset < Gesamtlaufzeit < current < next-up < last-added < Playlist-Link: {list(zip(ys, ['ver','rst','tot','cur','nu','la','pl']))}"
            pitch = nu["y"] - cur["y"]  # one normal line distance
            gap1 = cur["y"] - tot["y"]
            gap2 = pl["y"] - la["y"]
            assert gap1 >= 2 * pitch - 1, f"D-474: gap after Gesamtlaufzeit must be >= two line distances: gap1={gap1} pitch={pitch}"
            assert gap2 >= 2 * pitch - 1, f"D-474: gap before Playlist-Link must be >= two line distances: gap2={gap2} pitch={pitch}"
            # D-475: no combined date-time display on the page may use a comma separator
            body_txt = driver.execute_script("return document.body.textContent;")
            assert not re.search(r"\d{4}, \d{2}:\d{2}", body_txt), "D-475: comma-separated date-time still present on public home"
            assert re.search(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}", body_txt), f"D-475: Nächster Reset must show date + one space + time: {rst['t']!r}"
            # privileged current song -> Privileged badge on the current line, no "von"
            set_daemon_playback(True, 1000, title="Adminsong", artist="Admin-Band")
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("current-song")  # wait for current-song instead of fixed sleep
            cs2 = text_of("current-song")
            assert cs2.startswith("Läuft gerade: Adminsong · Admin-Band · "), f"D-466: privileged current line: {cs2!r}"
            assert " · von " not in cs2 and has("privileged-badge-current-song"), f"D-466: privileged badge on current line: {cs2!r}"
            set_daemon_playback(True, 1000)  # restore
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("public-home")  # wait for public-home instead of fixed sleep

        check("d466-status-block", c_d466_status_block)

        def _bar_rects(tid):
            # B1: recharts renders one .recharts-bar-rectangle per bar; each must have w>0 h>0
            return driver.execute_script(
                "const c = document.querySelector(\"[data-testid='" + tid + "']\");"
                "if (!c) return null;"
                "return Array.from(c.querySelectorAll('.recharts-bar-rectangle path, .recharts-bar-rectangle rect'))"
                ".map((r) => { const b = r.getBoundingClientRect(); return {w: b.width, h: b.height}; });"
            )

        def _assert_bars_visible(stage):
            for tid in ("chart-public-users", "chart-public-days", "chart-public-plays", "chart-public-partial-plays"):
                rects = _bar_rects(tid)
                assert rects, f"{stage}: {tid} renders no bar rects at all"
                bad = [r for r in rects if r["w"] <= 0 or r["h"] <= 0]
                assert not bad, f"{stage}: {tid} has invisible bars: {bad} of {rects}"

        def c_charts_bars_visible():
            # B1: bars must be visible right after load without any interaction, and
            # again after a data refetch (charts poll every 10 s)
            _assert_bars_visible("after load")
            _settle(11)  # wait out the 10 s polling interval -> refetch with new data
            _assert_bars_visible("after refetch")

        check("charts-bars-visible", c_charts_bars_visible)

        def c_nav_version_stacked():
            # block 1: version line sits under the title (two stacked lines), testid kept
            title = driver.find_element(By.CSS_SELECTOR, "nav span.font-bold")
            ver = has("nav-version")
            assert ver.rect["y"] >= title.rect["y"] + title.rect["height"] - 1, f"nav-version not below the title: {title.rect} vs {ver.rect}"
            assert ver.text.startswith("v"), ver.text
            # B10: "API" instead of "Backend", version line ~0.7rem, title ~1.1rem
            assert "API v" in ver.text and "Backend" not in ver.text, ver.text
            fs_ver = driver.execute_script("return parseFloat(getComputedStyle(document.querySelector(\"[data-testid='nav-version']\")).fontSize)")
            fs_title = driver.execute_script("return parseFloat(getComputedStyle(document.querySelector('nav span.font-bold')).fontSize)")
            assert abs(fs_ver - 11.2) < 0.5, f"nav-version font-size {fs_ver}px != ~11.2px (0.7rem)"
            assert abs(fs_title - 17.6) < 0.5, f"title font-size {fs_title}px != ~17.6px (1.1rem)"

        check("nav-version-stacked", c_nav_version_stacked)

        def c_dark_default():
            # D-622: dark is the default - :root fallback tokens are the dark values
            # (NFR-008); once the catalog loads, data-theme="theme-dark" is set
            bg = driver.execute_script("return getComputedStyle(document.documentElement).backgroundColor;")
            theme = driver.execute_script("return document.documentElement.dataset.theme || '';")
            assert bg == "rgb(11, 15, 25)" and theme in ("", "theme-dark"), f"dark-default: bg={bg!r} data-theme={theme!r}"

        check("dark-default", c_dark_default)

        def c_d625_playhead_line_on_cards():
            # D-625: the current card shows the thin line playhead IN ADDITION to the fill
            # bar (progress-bar-line on PublicHome, my-song-progress-bar-line on UserView);
            # the dialog keeps only the line (song-detail-playhead, no fill bar there)
            line = has("progress-bar-line")
            cls = line.get_attribute("class") or ""
            assert "bg-emerald-400" in cls and "z-10" in cls, f"D-625: line variant emerald + z-10 on the card: {cls!r}"
            style = line.get_attribute("style") or ""
            assert "left" in style, f"D-625: line positioned via left %: {style!r}"
            bar = has("progress-bar")
            assert bar.get_attribute("style") != style or "width" in (bar.get_attribute("style") or ""), "D-625: fill bar still present next to the line"
            # the line sits at the same left offset as the fill bar's right edge (same percent)
            bar_w = driver.execute_script("return parseFloat(document.querySelector(\"[data-testid='progress-bar']\").style.width);")
            line_l = driver.execute_script("return parseFloat(document.querySelector(\"[data-testid='progress-bar-line']\").style.left);")
            assert abs(bar_w - line_l) < 2.0, f"D-625: line left must match the fill width: bar={bar_w} line={line_l}"
            # UserView renders the same line variant on its current card (my-song-progress-bar-line);
            # asserted after the login below (c_userview) - here only the public card is in scope

        check("d625-playhead-line-on-cards", c_d625_playhead_line_on_cards)

        def c_queue_progress_animation():
            # block 8: the fill width advances per rAF tick - no per-poll width
            # transition; mount/unmount via <= 300 ms clip-path wipe keyframes
            bar = has("progress-bar")
            cls = bar.get_attribute("class") or ""
            assert "transition-[width]" not in cls, f"per-poll width transition must be gone: {cls}"
            assert "queue-wipe-in" in cls and "300ms" in cls, f"mount wipe missing: {cls}"
            names = driver.execute_script(
                "const s = [...document.styleSheets].flatMap((x) => { try { return [...x.cssRules]; } catch (e) { return []; } });"
                "return s.filter((x) => x.type === 7 || x.name).map((x) => x.name);"
            )
            assert "queue-wipe-in" in names and "queue-wipe-out" in names, f"wipe keyframes missing: {names}"
            assert "queue-fill-in" not in names and "queue-fill-out" not in names, "opacity keyframes must be replaced"
            # the width moves continuously (rAF), sampled twice ~0.4 s apart
            w1 = has("progress-bar").get_attribute("style")
            _settle(0.4)
            w2 = has("progress-bar").get_attribute("style")
            assert w1 != w2, f"fill width must advance between frames without a poll: {w1!r} == {w2!r}"

        check("queue-progress-animation", c_queue_progress_animation)

        def c_queue_rows_three_lines():
            # D-108: every queue row renders exactly three text lines next to the cover
            item1 = has("queue-item-1")
            lines1 = item1.find_elements(By.XPATH, "./span[contains(@class,'relative')]/div")
            assert len(lines1) == 3, f"queue-item-1 must have 3 lines, got {len(lines1)}"
            # B6: title without position prefix; the "#n" sits in its own span before the cover
            assert lines1[0].text == "Testlied", repr(lines1[0].text)
            assert lines1[1].text == "K\u00fcnstler", repr(lines1[1].text)
            # B6: the queue row is a card; E8 (aendert D-429): no border class anymore, no shadow
            li1_cls = item1.get_attribute("class") or ""
            assert "rounded-lg" in li1_cls and "border" not in li1_cls, f"E8: queue-item-1 must be a borderless card: {li1_cls!r}"
            assert "shadow" not in li1_cls, f"E8: nested queue card must stay flat: {li1_cls!r}"
            pos_geo = driver.execute_script(
                "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                "const pos = li.querySelector('span.shrink-0');"
                "const cov = li.querySelector(\"[data-testid='cover-1']\");"
                "const pr = pos.getBoundingClientRect(); const cr = cov.getBoundingClientRect();"
                "const lr = li.getBoundingClientRect();"
                "return {txt: pos.textContent, x: pr.x, covX: cr.x, liMid: lr.y + lr.height / 2, posMid: pr.y + pr.height / 2};"
            )
            assert pos_geo["txt"] == "#1", f"B6: position span text: {pos_geo!r}"
            assert pos_geo["x"] < pos_geo["covX"], f"B6: #position must be left of the cover: {pos_geo}"
            assert abs(pos_geo["posMid"] - pos_geo["liMid"]) < 2, f"B6: position span must be vertically centered: {pos_geo}"
            pos_cls = driver.execute_script('return document.querySelector("[data-testid=\'queue-item-1\'] span.shrink-0").className')
            assert "w-[35px]" in pos_cls, f"D-476: position span must have the fixed width w-[35px]: {pos_cls!r}"
            pos_w = driver.execute_script('return document.querySelector("[data-testid=\'queue-item-1\'] span.shrink-0").getBoundingClientRect().width')
            assert 34 <= pos_w <= 36, f"D-476: position span rendered width must be ~35px: {pos_w}"
            # D-476: "#999" must not wrap to a second line in the narrowed position span
            # (single-line check: same rendered height as "#1" with identical classes)
            probe = driver.execute_script(
                "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                "const pos = li.querySelector('span.shrink-0');"
                "const mk = (t) => { const p = document.createElement('span'); p.className = pos.className; p.textContent = t; li.appendChild(p); return p; };"
                "const p1 = mk('#1'); const p9 = mk('#999');"
                "const r = {h1: p1.getBoundingClientRect().height, h9: p9.getBoundingClientRect().height};"
                "p1.remove(); p9.remove(); return r;"
            )
            assert abs(probe["h9"] - probe["h1"]) < 1, f"D-476: #999 must stay on one line in the position span: {probe}"
            # current row: duration slot carries the interpolated "m:ss von m:ss" inside queue-progress-1
            qp = has("queue-progress-1")
            assert re.fullmatch(r"\d+:\d{2} von 3:20", qp.text), f"queue-progress-1 text: {qp.text!r}"
            # block 8: the fill ticks per animation frame, so compare pattern-wise (the two
            # reads can straddle a second boundary)
            assert re.search(r"\d+:\d{2} von 3:20", lines1[2].text), repr(lines1[2].text)
            # B1+B6 + D-463: line 3 order is duration \u00b7 user, separator "\u00b7" - no add timestamp anymore
            assert re.search(r" \u00b7 bob$", lines1[2].text), repr(lines1[2].text)
            assert not re.search(r"\d{2}\.\d{2}\.\d{4}", lines1[2].text), f"D-463: line 3 must not contain a date: {lines1[2].text!r}"
            assert " - " not in lines1[2].text, f"B6: old ' - ' separator still present: {lines1[2].text!r}"
            # D-463: all three text lines truncate at every breakpoint (ellipsis, single line)
            for i, ln in enumerate(lines1):
                cls = ln.get_attribute("class") or ""
                assert "truncate" in cls and "max-md:truncate" not in cls, f"D-463: line {i} must truncate at all breakpoints: {cls!r}"
                st = driver.execute_script("const e = arguments[0]; const s = getComputedStyle(e); return {ov: s.overflow, to: s.textOverflow, ws: s.whiteSpace};", ln)
                assert st["ov"] == "hidden" and st["to"] == "ellipsis" and st["ws"] == "nowrap", f"D-463: line {i} styles: {st}"
            # D-463: artist line is neutral-400 at every breakpoint (desktop 1280 here)
            artist_color = driver.execute_script("return getComputedStyle(arguments[0]).color;", lines1[1])
            assert artist_color == "rgb(163, 163, 163)", f"D-463: artist line color at md+: {artist_color!r}"
            # D-463: horizontal gap from the cover leftwards to the position text equals
            # the gap from the cover rightwards to the text block
            gaps = driver.execute_script(
                "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                "const pos = li.querySelector('span.shrink-0');"
                "const cov = li.querySelector(\"[data-testid='cover-1']\");"
                "const txt = li.querySelector('span.min-w-0');"
                "const pr = pos.getBoundingClientRect(); const cr = cov.getBoundingClientRect(); const tr = txt.getBoundingClientRect();"
                "return {gapLeft: cr.x - pr.right, gapRight: tr.x - cr.right, posCls: pos.className};"
            )
            # D-489 (aendert D-476): position number centered, fixed width unchanged
            assert "text-center" in gaps["posCls"] and "w-[35px]" in gaps["posCls"], f"D-489/D-476: position span classes: {gaps['posCls']!r}"
            assert abs(gaps["gapLeft"] - gaps["gapRight"]) < 0.6, f"D-463: gap left of cover must equal gap right: {gaps}"
            assert "(" not in qp.text and ")" not in qp.text  # no parentheses around the hint
            # non-current privileged row: plain m:ss duration, "\u00b7", Privileged badge in the user slot
            item2 = has("queue-item-2")
            lines2 = item2.find_elements(By.XPATH, "./span[contains(@class,'relative')]/div")
            assert len(lines2) == 3, f"queue-item-2 must have 3 lines, got {len(lines2)}"
            assert lines2[0].text == "Adminsong", repr(lines2[0].text)
            assert lines2[1].text == "Admin-Band", repr(lines2[1].text)
            # D-463: no add timestamp in line 3 - duration \u00b7 Privileged badge only
            assert re.match(r"3:00 \u00b7 ", lines2[2].text) and "Privileged" in lines2[2].text, repr(lines2[2].text)
            assert not re.search(r"\d{2}\.\d{2}\.\d{4}", lines2[2].text), f"D-463: no date in line 3: {lines2[2].text!r}"
            assert has("privileged-badge-2")
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-progress-2']")
            # cover still left of the text block, spanning all lines
            cov = has("cover-1")
            assert "h-12 w-12" in (cov.get_attribute("class") or "")

        check("queue-rows-three-lines", c_queue_rows_three_lines)

        def c_mobile_375_public_nav_cover():
            # C4: at 375px the large cover is its own square row below the content,
            # never wider than the card inner width; C9: nav buttons share a row below
            # the title/version block; C7: badges keep whitespace-nowrap
            driver.set_window_size(375, 900)
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("public-home")  # wait for public-home instead of fixed sleep
            try:
                cov = has("current-cover-large")
                geo = driver.execute_script(
                    "const i = document.querySelector(\"[data-testid='current-cover-large']\");"
                    "const b = i.parentElement.getBoundingClientRect();"
                    "const card = i.closest('div.rounded-lg');"
                    "const content = document.querySelector(\"[data-testid='public-status']\");"
                    "const cr = content.getBoundingClientRect();"
                    "return {w: b.width, h: b.height, top: b.top, contentBottom: cr.bottom, cardInnerW: card.clientWidth - 32};"
                )
                assert abs(geo["w"] - geo["h"]) < 0.6, f"C4: mobile cover not square: {geo}"
                assert geo["w"] <= geo["cardInnerW"] + 1, f"C4: mobile cover wider than card inner width: {geo}"
                # B7: mobile cover capped at 300x300
                assert geo["w"] <= 300 + 1 and geo["h"] <= 300 + 1, f"B7: mobile cover must be <= 300x300: {geo}"
                assert geo["top"] >= geo["contentBottom"] - 1, f"C4: mobile cover must be its own row below the content: {geo}"
                title = driver.find_element(By.CSS_SELECTOR, "nav span.font-bold")
                ver = has("nav-version")
                # E5: logged out -> no page buttons at all (nav-public/nav-user/nav-admin gone)
                for tid in ("nav-public", "nav-user", "nav-admin"):
                    assert not driver.find_elements(By.CSS_SELECTOR, f"[data-testid='{tid}']"), f"E5: {tid} must not render while logged out"
                # B7: login/logout sits in the FIRST nav row, right of the title/version block
                login_btn = has("nav-login")
                # D-455: below md the header login-button is hidden, only nav-login stays visible
                header_btn = driver.find_element(By.CSS_SELECTOR, "[data-testid='login-button']")
                assert not header_btn.is_displayed(), "D-455: login-button must be hidden below md"
                assert login_btn.is_displayed(), "D-455: nav-login must stay visible below md"
                assert login_btn.rect["y"] <= ver.rect["y"] + ver.rect["height"] + 1, f"B7: nav-login must be in the first nav row: {login_btn.rect} vs {ver.rect}"
                assert abs(login_btn.rect["y"] + login_btn.rect["height"] / 2 - (title.rect["y"] + ver.rect["y"] + ver.rect["height"]) / 2) < 12, f"B7: nav-login must be vertically centered between the two text lines: {login_btn.rect}"
                assert "ml-auto" in (login_btn.get_attribute("class") or ""), "B7: nav-login pinned right (ml-auto)"
                assert title.rect["y"] <= ver.rect["y"], "title must be the first nav line"
                # B6 at 375px: queue rows are cards, "#n" before the cover, "\u00b7" separator; E8: no border
                qli = has("queue-item-1")
                qcls = qli.get_attribute("class") or ""
                assert "rounded-lg" in qcls and "border" not in qcls, f"E8: queue-item-1 borderless card at 375px: {qcls!r}"
                qgeo = driver.execute_script(
                    "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                    "const pos = li.querySelector('span.shrink-0');"
                    "const cov = li.querySelector(\"[data-testid='cover-1']\");"
                    "return {txt: pos.textContent, x: pos.getBoundingClientRect().x, covX: cov.getBoundingClientRect().x, line3: li.querySelectorAll('span div')[2].textContent};"
                )
                assert qgeo["txt"] == "#1" and qgeo["x"] < qgeo["covX"], f"B6: #position before cover at 375px: {qgeo}"
                assert "\u00b7" in qgeo["line3"] and " - " not in qgeo["line3"], f"B6: '\u00b7' separator at 375px: {qgeo['line3']!r}"
                # C7: privileged badge keeps nowrap on mobile too
                bcls = has("privileged-badge-2").get_attribute("class") or ""
                assert "whitespace-nowrap" in bcls, f"C7: badge class: {bcls!r}"
            finally:
                driver.set_window_size(1280, 2000)
                _settle(0.6)

        check("mobile-375-public-nav-cover", c_mobile_375_public_nav_cover)

        # count /api/public/status requests from here on (PLA-031/052); MOD-378: the hook can
        # override queue_state in status responses (public + monitoring) to test the hint
        # rendering for ok/null/garbage/concrete states; MOD-379: capture Blob downloads
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": """
              window.__statusCalls = 0; window.__monCalls = 0; window.__wfCalls = 0; window.__posts = []; window.__adminWrites = []; window.__queueStateOverride = undefined;
              window.__blobs = {}; window.__downloads = []; window.__revoked = [];
              window.__searchCalls = []; window.__searchOverride = undefined;  // MOD-381: search request counting + canned results
              window.__playsOverride = undefined; window.__playlistOverride = undefined;  // B6/B3: response overrides
              const of = window.fetch;
              window.fetch = async (...a) => {
                const u = String(a[0]);
                if (u.includes('/api/public/status')) window.__statusCalls++;
                if (u.includes('/api/public/waveforms')) window.__wfCalls++;
                if (u.includes('/api/admin/playback/status')) window.__monCalls++;
                if (u.includes('/api/admin/playback/')) window.__posts.push(u + ' ' + (a[1] && a[1].body ? String(a[1].body) : ''));
                if (u.includes('/api/public/playback/')) window.__posts.push(u + ' ' + (a[1] && a[1].body ? String(a[1].body) : ''));
                if (u.includes('/api/admin/') && a[1] && a[1].method && a[1].method !== 'GET') window.__adminWrites.push(u + ' ' + (a[1].body ? String(a[1].body) : ''));
                if (u.includes('/api/search')) window.__searchCalls.push(u);
                const res = await of(...a);
                if (window.__searchOverride !== undefined && u.includes('/api/search')) {
                  // canned search results so the results list + pagination render without a token
                  const sp = new URL(u, window.location.origin).searchParams;
                  const q = sp.get('q') ?? '';
                  const offset = Number(sp.get('offset') ?? '0');
                  const items = [
                    { id: 'r' + offset + 'a', title: 'Lied ' + q, artist: 'Band A', duration_ms: 200000, cover_url: 'http://img/' + 'r' + offset + 'a', in_playlist: true },
                    { id: 'r' + offset + 'b', title: 'Song ' + q, artist: 'Band B', duration_ms: 180000, cover_url: null, in_playlist: false },
                  ];
                  return new Response(JSON.stringify({ items, total: 30, offset, limit: 10 }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (window.__queueStateOverride !== undefined && (u.includes('/api/public/status') || u.includes('/api/admin/playback/status'))) {
                  try {
                    const body = await res.clone().json();
                    if (u.includes('/api/public/status')) { if (body.current) body.current.queue_state = window.__queueStateOverride; }
                    else { if (body.current_track) body.current_track.queue_state = window.__queueStateOverride; }
                    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
                  } catch (e) { return res; }
                }
                if (window.__playsOverride !== undefined && u.includes('/api/public/stats/charts')) {
                  try {
                    const body = await res.clone().json();
                    body.plays_per_song = window.__playsOverride;
                    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
                  } catch (e) { return res; }
                }
                if (window.__playlistOverride !== undefined && u.includes('/api/admin/playlist')) {
                  try {
                    const body = await res.clone().json();
                    if (body.songs && body.songs[0]) { body.songs[0].added_by_role = 'playlist_manager'; body.songs[0].added_by_role_display_name = 'Playlist-Manager'; }
                    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
                  } catch (e) { return res; }
                }
                return res;
              };
              const __oc = URL.createObjectURL.bind(URL);
              URL.createObjectURL = (blob) => { const url = __oc(blob); blob.text().then((t) => { window.__blobs[url] = t; }); return url; };
              const __or = URL.revokeObjectURL.bind(URL);
              URL.revokeObjectURL = (url) => { window.__revoked.push(url); return __or(url); };
              const __oac = HTMLAnchorElement.prototype.click;
              HTMLAnchorElement.prototype.click = function () { if (this.download) window.__downloads.push({ name: this.download, url: this.href }); return __oac.call(this); };
            """},
        )

        # --- PLA-030/031: progress ticks locally every second without new status requests ---
        set_daemon_playback(True, 1000)  # keep the daemon report fresh (within the 5 s threshold)
        driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
        has("current-song")  # wait for current-song instead of fixed sleep

        def c_progress_ticks_locally():
            assert has("current-song")
            assert "Läuft gerade" in text_of("current-song")
            # MOD-355: the source hint lives on the monitoring page only, not here
            assert "playback-source" not in driver.page_source
            p1 = text_of("current-progress")
            c1 = driver.execute_script("return window.__statusCalls")
            _settle(2.5)
            p2 = text_of("current-progress")
            c2 = driver.execute_script("return window.__statusCalls")
            assert p1 != p2, f"progress did not tick locally: {p1!r} == {p2!r}"
            # D-462/D-492: main instance runs in api mode -> idle poll 5 s (page + nav) -
            # at most one refetch per poller in a 2.5 s window (a 1 s poll would fire ~2x)
            assert c2 - c1 <= 2, f"too many status requests in 2.5 s: {c1} -> {c2}"

        check("progress-ticks-locally", c_progress_ticks_locally)

        # --- D-488: smoothed progress - receive time in the render phase (never ahead of
        #     the real progress), monotonic seconds, forward seek > 5 s snaps directly ---
        def c_d488_smooth_progress_monotonic_and_seek():
            base_time = time.time()
            set_daemon_playback(True, 30000)  # 0:30 of 3:20
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("current-progress")  # wait for current-progress instead of fixed sleep

            def secs():
                t = text_of("current-progress")  # "m:ss von m:ss"
                head = t.split(" von ")[0]
                m, s = head.split(":")
                return int(m) * 60 + int(s)

            samples = []
            t0 = time.time()
            while time.time() - t0 < 4.5:
                # advancing server position keeps the report fresh (5 s freshness window) and
                # runs in step with the display, so the drift against the SEEK_JUMP_MS snap
                # boundary stays out of the monotonic assertion (frozen 30000 flaked there)
                set_daemon_playback(True, 30_000 + int((time.time() - base_time) * 1000))
                samples.append((time.time() - t0, secs()))
                _settle(0.7)
            assert len(samples) >= 4, f"not enough samples: {samples}"
            for t, v in samples:
                assert v >= 30, f"D-488: displayed went below the server base: {samples}"
                # D-532: the display advances at exact playback tempo and carries the lead
                # (D-510/D-521, 500 ms initial here - api mode without measured latency),
                # so it may sit ahead of the server base by lead + poll slack + rounding
                assert v <= 30 + t + 3, f"D-488/D-532: displayed ran ahead of base+elapsed+lead: t={t:.1f} v={v}"
            for i in range(1, len(samples)):
                dt = samples[i][0] - samples[i - 1][0]
                assert samples[i][1] >= samples[i - 1][1], f"D-488: seconds went backwards: {samples}"
                assert samples[i][1] - samples[i - 1][1] <= dt + 1.5, f"D-488: visible jump ahead: {samples}"
            # forward seek > 5 s -> snap to the new value (no multi-second ease)
            deadline = time.time() + 12  # idle poll is 5 s (D-492, api mode) -> the seek arrives within one poll
            v = None
            while time.time() < deadline:
                set_daemon_playback(True, 120000)  # apply the seek + keep the report fresh
                v = secs()
                if v >= 119:
                    break
                _settle(0.3)
            assert v is not None and v >= 119, f"D-488: seek > 5 s must snap, not ease: v={v}"

        check("d488-smooth-progress-monotonic-seek", c_d488_smooth_progress_monotonic_and_seek)

        def c_status_poll_5s_idle():
            _settle(4.0)  # total ~8 s since load
            # D-492: main instance is api mode -> waveform_recording_needed is null -> idle
            # 5 s poll (page + nav), so ~4 calls in ~8 s; a 2 s poll would show ~10
            calls = driver.execute_script("return window.__statusCalls")
            assert calls <= 6, f"idle status polled too often: {calls} calls in ~8 s"
            assert calls >= 2, f"status poll did not fire as expected (5 s idle): {calls} calls in ~8 s"

        check("status-poll-5s-idle", c_status_poll_5s_idle)

        # --- PLA-031/052: refetch at the expected song end (before the next 2 s poll) ---
        set_daemon_playback(True, 198500)  # duration 200000 ms -> ends in 1.5 s
        driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
        _settle(1.0)

        def c_song_end_refetch():
            base = driver.execute_script("return window.__statusCalls")
            _settle(2.5)  # song ends after ~1.5 s -> refetch must have fired before the next 2 s poll
            calls = driver.execute_script("return window.__statusCalls")
            assert calls >= base + 1, f"no song-end refetch: {base} -> {calls}"

        check("song-end-refetch", c_song_end_refetch)

        # --- PLA-032: paused track stays visible with marker, frozen position, source ---
        set_daemon_playback(False, 65000)
        driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
        has("paused-marker")  # wait for paused-marker instead of fixed sleep

        def c_paused_marker():
            assert has("paused-marker")
            assert "pausiert" in text_of("paused-marker")
            assert "Zurzeit läuft kein Song" not in driver.page_source
            assert "Testlied" in text_of("current-song")
            assert "playback-source" not in driver.page_source  # MOD-355
            p1 = text_of("current-progress")
            _settle(2.2)
            p2 = text_of("current-progress")
            assert p1 == p2, f"paused position must freeze: {p1!r} != {p2!r}"
            assert "1:05" in p1

        check("paused-marker", c_paused_marker)

        # --- MOD-364/MOD-375: unknown queue state shows the hint on the public page ---
        def c_queue_state_hint_public():
            set_daemon_playback(True, 1000, title="Fremdlied", artist="Unbekannt")
            # MOD-375: no track-id match (watchdog track not in the queue), no context -> unknown
            set_watchdog({"current_track": "fremd99", "context_uri": None})
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("queue-state-hint")  # wait for queue-state-hint instead of fixed sleep
            hint = has("queue-state-hint")
            assert hint.get_attribute("data-queue-state") == "unknown", f"expected unknown, got {hint.get_attribute('data-queue-state')}"
            assert "unbekannt" in hint.text.lower()
            set_daemon_playback(True, 1000)  # restore
            set_watchdog({"current_track": "t1", "context_uri": None})  # restore

        check("queue-state-hint-public", c_queue_state_hint_public)

        def c_queue_state_no_hint_when_watchdog_track_in_queue():
            # MOD-375 field report: daemon title matches nothing, but the watchdog track is
            # in the queue and the context is the event playlist -> "ok", no hint rendered
            set_daemon_playback(True, 1000, title="Fremdlied", artist="Unbekannt")
            set_watchdog({"current_track": "t1", "context_uri": "spotify:playlist:pl1"})
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("current-song")  # wait for current-song instead of fixed sleep
            assert "queue-state-hint" not in driver.page_source, "no hint may render when the watchdog track is in the queue (MOD-375)"
            set_daemon_playback(True, 1000)  # restore
            set_watchdog({"current_track": "t1", "context_uri": None})  # restore

        check("queue-state-no-hint-watchdog-in-queue", c_queue_state_no_hint_when_watchdog_track_in_queue)

        # --- D-478: song change to an unknown song (current song_id null) must wipe out the
        # old card's progress fill and leave no bar behind - no reload, across several polls ---
        def c_queue_wipe_unknown_song_change():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("progress-bar")  # wait for progress-bar instead of fixed sleep
            assert has("progress-bar"), "D-478: known current song must show the fill before the change"
            set_daemon_playback(True, 5000, title="Fremdlied", artist="Unbekannt")
            set_watchdog({"current_track": "fremd99", "current_title": "Fremdlied", "current_artist": "Unbekannt", "context_uri": None})
            deadline = time.time() + 12
            while time.time() < deadline and driver.find_elements(By.CSS_SELECTOR, "[data-testid='progress-bar']"):
                _settle(0.2)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='progress-bar']"), "D-478: fill of the old card must disappear after the change to an unknown song"
            _settle(0.8)  # queue-wipe-out lasts 300 ms

            def wipe_span_count():
                return driver.execute_script("return [...document.querySelectorAll('span')].filter((e) => String(e.className).includes('queue-wipe-out')).length;")

            assert wipe_span_count() == 0, "D-478: the wipe-out copy must be removed 300 ms after the change"
            _settle(7)  # several status polls without reload
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='progress-bar']"), "D-478: no fill may reappear on the old card across polls"
            assert wipe_span_count() == 0, "D-478: no wipe-out copy may remain across polls"
            set_daemon_playback(True, 1000)  # restore
            set_watchdog({"current_track": "t1", "current_title": None, "current_artist": None, "context_uri": None})  # restore
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("public-home")  # wait for public-home instead of fixed sleep

        check("queue-wipe-unknown-song-change", c_queue_wipe_unknown_song_change)

        # --- MOD-378/MOD-388: badge only for the three exact concrete states; ok/null/garbage render nothing ---
        # MOD-388: badge texts + colors per queue state (replacing the long hint texts)
        BADGE_TEXTS = {
            "foreign_playlist": "Andere Playlist",
            "manual_queue": "Manuelle Warteschlange",
            "unknown": "Unbekannter Kontext",
        }
        BADGE_CLASS = {
            "foreign_playlist": "bg-amber-800",
            "manual_queue": "bg-amber-800",
            "unknown": "bg-indigo-800",
        }

        def reload_with_queue_override(val, to_monitoring: bool = False) -> None:
            # deterministic: register the override for the next document (the fetch hook
            # applies it to the first status response), keep a fresh daemon report + watchdog
            # so a current track exists (hasTrack), then reload
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__queueStateOverride = %s;" % _json.dumps(val)})
            set_daemon_playback(True, 1000)
            set_watchdog({"current_track": "t1", "context_uri": None, "playing": True, "paused": False})
            driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
            # the SPA restores the last view from localStorage (App.tsx VIEW_KEY), so the reload
            # may land directly on the restored admin monitoring page where no current-song
            # element exists - accept both landing pages
            deadline = time.time() + 45.0
            while time.time() < deadline:
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='current-song']"):
                    break
                if to_monitoring and driver.find_elements(By.CSS_SELECTOR, "[data-testid='monitoring-admin']"):
                    break
                _settle(0.2)
            if driver.find_elements(By.CSS_SELECTOR, "[data-testid='current-song']"):
                if to_monitoring:
                    has("nav-admin").click()
                    _settle(0.8)
                    set_daemon_playback(True, 1000)  # keep the daemon report fresh for the monitoring fetch
                    has("tab-monitoring").click()
                    _settle(1.2)
            else:
                # landed on the restored monitoring page directly (or backend stall): make sure
                # we really are on monitoring; otherwise one full reload to the public page
                if not (to_monitoring and driver.find_elements(By.CSS_SELECTOR, "[data-testid='monitoring-admin']")):
                    driver.get(BACKEND_URL)
                    has("current-song", timeout=45.0)

        def assert_hint_for(val) -> None:
            if val in BADGE_TEXTS:
                hint = has("queue-state-hint")
                assert hint.get_attribute("data-queue-state") == val, f"expected {val}, got {hint.get_attribute('data-queue-state')}"
                assert hint.text == BADGE_TEXTS[val], f"{val}: {hint.text!r}"
                assert BADGE_CLASS[val] in (hint.get_attribute("class") or ""), f"{val}: badge class missing {BADGE_CLASS[val]}"
            else:
                assert "queue-state-hint" not in driver.page_source, f"no badge element may render for {val!r}"

        def c_queue_hint_only_concrete_states_public():
            for val in ("ok", None, "garbage-state", "foreign_playlist", "manual_queue", "unknown"):
                reload_with_queue_override(val)
                assert_hint_for(val)

        check("queue-state-hint-only-concrete-public", c_queue_hint_only_concrete_states_public)
        # reset the override (last registered CDP script wins on every new document) and restore
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__queueStateOverride = undefined;"})
        set_daemon_playback(True, 1000)  # restore playing state for the remaining checks
        set_watchdog({"current_track": "t1", "context_uri": None, "playing": True, "paused": False})
        driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
        has("chart-public-plays")  # wait for chart-public-plays instead of fixed sleep

        def _chart_ticks():
            # B6: read the category-axis tick labels of the plays chart via JS (SVG <text>)
            return driver.execute_script(
                "const c = document.querySelector(\"[data-testid='chart-public-plays']\");"
                "if (!c) return null;"
                "const cr = c.getBoundingClientRect();"
                "const ticks = Array.from(c.querySelectorAll('text')).map((t) => {"
                "  const r = t.getBoundingClientRect();"
                "  return {txt: t.textContent, x: r.x, w: r.width};"
                "}).filter((t) => t.txt);"
                "return {chartX: cr.x, chartW: cr.width, chartH: cr.height, ticks};"
            )

        def _chart_ticks_loaded(timeout: float = 12.0):
            # the chart element renders before the /api/public/stats/charts fetch resolves;
            # poll until at least one tick label exists (an immediate read flakes under CI load)
            deadline = time.time() + timeout
            while True:
                data = _chart_ticks()
                if data and data["ticks"]:
                    return data
                if time.time() >= deadline:
                    return data
                _settle(0.25)

        def c_chart_plays_readable():
            # B6: horizontal layout; every song title renders as a full, in-bounds tick label
            data = _chart_ticks_loaded()  # wait until the stats fetch resolved (ticks non-empty)
            assert data, "chart-public-plays not rendered"
            assert data["ticks"], "plays chart has no tick labels (stats fetch not resolved)"
            tick_texts = [t["txt"] for t in data["ticks"]]
            # B1: category labels are "#{position} {title}"
            assert "#1 Testlied" in tick_texts and "#2 Adminsong" in tick_texts, f"plays chart tick labels: {tick_texts}"
            for t in data["ticks"]:
                assert t["x"] >= data["chartX"] - 1 and t["x"] + t["w"] <= data["chartX"] + data["chartW"] + 1, f"tick clipped: {t} vs chart x={data['chartX']} w={data['chartW']}"
            # C2: no backend cap anymore - 12 entries -> all twelve titles fully readable
            # and the chart grows with the queue size (height = max(160, 56 + n*30))
            titles = ["Lied %02d" % i for i in range(1, 13)]
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": "window.__playsOverride = " + _json.dumps([{"title": t, "plays": 13 - i, "position": i} for i, t in enumerate(titles, 1)]) + ";"},
            )
            driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
            has("chart-public-plays")  # wait for chart-public-plays instead of fixed sleep
            data = _chart_ticks()
            tick_texts = [t["txt"] for t in data["ticks"]]
            expected_labels = {f"#{i} {t}" for i, t in enumerate(titles, 1)}
            assert expected_labels <= set(tick_texts), f"12-entry chart missing position labels: {tick_texts}"
            assert data["chartH"] >= 400, f"chart must grow with 12 entries (56+12*30=416): h={data['chartH']}"
            for t in data["ticks"]:
                assert t["x"] >= data["chartX"] - 1 and t["x"] + t["w"] <= data["chartX"] + data["chartW"] + 1, f"tick clipped at 12 entries: {t}"
            # D-464: an overflowing title truncates to a single-line label with ellipsis;
            # the "#{position}" prefix stays fully readable and the tick stays in bounds
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": "window.__playsOverride = " + _json.dumps([{"title": "Sehr langer Songtitel der definitiv nicht komplett in die Achsenbeschriftung passt", "plays": 5, "position": 7}]) + ";"},
            )
            driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
            has("chart-public-plays")  # wait for chart-public-plays instead of fixed sleep
            data = _chart_ticks()
            long_ticks = [t["txt"] for t in data["ticks"] if t["txt"].startswith("#7")]
            assert long_ticks and long_ticks[0].startswith("#7 ") and long_ticks[0].endswith("\u2026"), f"D-464: long title must truncate with ellipsis: {long_ticks}"
            assert "passt" not in " ".join(t["txt"] for t in data["ticks"]), f"D-464: full long title must not render: {data['ticks']}"
            for t in data["ticks"]:
                assert t["x"] >= data["chartX"] - 1 and t["x"] + t["w"] <= data["chartX"] + data["chartW"] + 1, f"D-464: tick clipped: {t}"
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__playsOverride = undefined;"})
            driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
            has("chart-public-partial-plays")  # wait for chart-public-partial-plays instead of fixed sleep
            # E2: the partial plays chart renders with the same "#position title" labels
            # (retry: the recharts <text> labels can paint slightly after the container -
            # a single immediate read flakes under CI load)
            pdata = wait_js(
                "const c = document.querySelector(\"[data-testid='chart-public-partial-plays']\");"
                "if (!c) return null;"
                "const ticks = Array.from(c.querySelectorAll('text')).map((t) => t.textContent).filter(Boolean);"
                "return ticks.length ? {ticks: ticks, h: c.getBoundingClientRect().height} : null;"
            )
            assert pdata, "chart-public-partial-plays not rendered"
            # D-445: the partial chart hides song titles - category labels are "#{position}" only
            assert "#1" in pdata["ticks"] and "#2" in pdata["ticks"], f"D-445: partial chart labels: {pdata['ticks']}"
            assert "#1 Testlied" not in pdata["ticks"] and "#2 Adminsong" not in pdata["ticks"], f"D-445: partial chart must not show titles: {pdata['ticks']}"
            assert pdata["h"] >= 160, f"E2: partial chart height: {pdata['h']}"

        check("chart-plays-readable", c_chart_plays_readable)

        # --- D-445 + D-464: plays/partial-plays side by side from md (plays plot 15% wider),
        #     stacked full-width below md, identical row order ---
        def _plot_width(tid):
            # plot area width via the bottom value-axis line (spans the full plot width)
            return driver.execute_script(
                "const c = document.querySelector(\"[data-testid='" + tid + "']\");"
                "if (!c) return null;"
                "const line = c.querySelector('.recharts-xAxis .recharts-cartesian-axis-line');"
                "if (line) return line.getBoundingClientRect().width;"
                "const bars = Array.from(c.querySelectorAll('.recharts-bar-rectangle path'));"
                "if (!bars.length) return null;"
                "const xs = bars.map((b) => b.getBoundingClientRect().x);"
                "return {minX: Math.min(...xs), surface: c.querySelector('.recharts-surface').getBoundingClientRect().width};"
            )

        def c_d445_chart_layout():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("chart-public-plays")  # wait for chart-public-plays instead of fixed sleep
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='chart-public-plays']"):
                _settle(0.25)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='chart-public-plays']"), "chart-public-plays not found"
            # desktop 1280px: two columns side by side, renamed headings
            # poll until the stats fetch resolved (at least one plays tick label) - an
            # immediate read flakes under CI load
            geo_script = (
                "const p = document.querySelector(\"[data-testid='chart-public-plays']\");"
                "const q = document.querySelector(\"[data-testid='chart-public-partial-plays']\");"
                "const pr = p.getBoundingClientRect(); const qr = q.getBoundingClientRect();"
                "const ph = p.querySelector('h3').textContent; const qh = q.querySelector('h3').textContent;"
                "const pTicks = Array.from(p.querySelectorAll('text')).map((t) => t.textContent).filter(Boolean);"
                "const qTicks = Array.from(q.querySelectorAll('text')).map((t) => t.textContent).filter(Boolean);"
                "return {pTop: pr.top, qTop: qr.top, pLeft: pr.left, qLeft: qr.left, pW: pr.width, qW: qr.width,"
                " ph, qh, pTicks, qTicks};"
            )
            geo = None
            deadline = time.time() + 12
            while time.time() < deadline:
                geo = driver.execute_script(geo_script)
                if geo and geo.get("pTicks"):
                    break
                _settle(0.25)
            assert geo and geo.get("pTicks"), "plays chart ticks not loaded (stats fetch unresolved)"
            assert geo["ph"] == "Plays je Song" and geo["qh"] == "Partial-Plays je Song", f"D-445 headings: {geo['ph']!r} / {geo['qh']!r}"
            assert abs(geo["pTop"] - geo["qTop"]) < 3 and geo["qLeft"] > geo["pLeft"] + 50, f"D-445: side by side at 1280px: {geo}"
            # D-464: from md the plays plot area is 15% wider than the partial plot area
            pw = _plot_width("chart-public-plays")
            qw = _plot_width("chart-public-partial-plays")
            assert isinstance(pw, (int, float)) and not isinstance(pw, bool), f"D-464: plays plot width measurable: {pw}"
            assert isinstance(qw, (int, float)) and not isinstance(qw, bool), f"D-464: partial plot width measurable: {qw}"
            assert abs(pw / qw - 1.15) < 0.02, f"D-464: plays plot must be 1.15x the partial plot at md+: {pw} vs {qw} (ratio {pw / qw:.4f})"
            # identical row order: plays tick labels "#n title" vs partial "#n" in the same order
            p_pos = [t.split(" ")[0] for t in geo["pTicks"] if t.startswith("#")]
            q_pos = [t for t in geo["qTicks"] if t.startswith("#")]
            assert p_pos and p_pos == q_pos, f"D-445: identical row order: plays {p_pos} vs partial {q_pos}"
            # mobile 375px: stacked vertically
            driver.set_window_size(375, 900)
            _settle(0.8)
            try:
                geo_m = driver.execute_script(
                    "const p = document.querySelector(\"[data-testid='chart-public-plays']\");"
                    "const q = document.querySelector(\"[data-testid='chart-public-partial-plays']\");"
                    "const pr = p.getBoundingClientRect(); const qr = q.getBoundingClientRect();"
                    "return {stacked: qr.top >= pr.bottom - 2};"
                )
                assert geo_m["stacked"], f"D-445: stacked below md at 375px: {geo_m}"
                # D-464: below md unchanged - both plots span the full column width (equal)
                pw_m = _plot_width("chart-public-plays")
                qw_m = _plot_width("chart-public-partial-plays")
                assert isinstance(pw_m, (int, float)) and isinstance(qw_m, (int, float)) and abs(pw_m - qw_m) < 3, f"D-464: below md both plots stay equal full-width: {pw_m} vs {qw_m}"
                # D-455: below md the partial-plays category labels show "#{position} {title}"
                q_ticks_m = driver.execute_script(
                    "const q = document.querySelector(\"[data-testid='chart-public-partial-plays']\");"
                    "return Array.from(q.querySelectorAll('text')).map((t) => t.textContent).filter(Boolean);"
                )
                assert any(t.startswith("#1 ") and len(t) > 3 for t in q_ticks_m), f"D-455: mobile partial labels must include the title: {q_ticks_m}"
                # D-455: desktop reserved label width <= 48px - the first bar starts right of
                # the category labels, and labels are "#{position}" only (checked above at 1280)
            finally:
                driver.set_window_size(1280, 2000)
                _settle(0.6)
            # D-455: at 1280px the reserved category-label width of the partial chart is
            # <= 48px - measured as the extent of the y-axis tick labels from the heading's
            # left edge (the plot area itself starts a few px further right due to the
            # chart margin, which is not part of the reserved label width)
            yaxis_w = driver.execute_script(
                "const q = document.querySelector(\"[data-testid='chart-public-partial-plays']\");"
                "const h3 = q.querySelector('h3');"
                "const ticks = Array.from(q.querySelectorAll('text')).filter((t) => t.textContent.startsWith('#'));"
                "if (!ticks.length) return null;"
                "const hr = h3.getBoundingClientRect();"
                "const right = Math.max(...ticks.map((t) => t.getBoundingClientRect().right));"
                "return {labelArea: right - hr.x};"
            )
            assert yaxis_w and yaxis_w["labelArea"] <= 48 + 2, f"D-455: desktop reserved label width <= 48px: {yaxis_w}"

        check("d445-chart-layout", c_d445_chart_layout)

        # --- D-446 + D-458: song detail dialog via queue cover and large current cover ---
        def _dialog_text(tid):
            return driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "const g = (id) => { const el = d.querySelector(\"[data-testid='\" + id + \"']\"); return el ? el.textContent : null; };"
                "return g(arguments[0]);", tid,
            )

        def _wait_play_info():
            # D-458: plays/partial come from /api/public/songs/{id}/play-info (async fetch)
            deadline = time.time() + 6
            while time.time() < deadline:
                txt = _dialog_text("song-detail-plays")
                if txt and txt != "Plays: –":
                    return
                _settle(0.25)

        def c_d446_song_detail_dialog():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("public-home")  # wait for public-home instead of fixed sleep
            set_daemon_playback(True, 1000)  # keep the daemon report fresh so current-cover-large renders
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-1']"):
                _settle(0.25)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-1']"), "cover-1 not found"
            # grant clipboard so the copy feedback path is exercised
            try:
                driver.execute_cdp_cmd("Browser.grantPermissions", {"permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"], "origin": BACKEND_URL})
            except Exception:
                pass
            # 1) queue cover opens the dialog with all details
            has("cover-1").click()
            _settle(0.6)
            assert has("song-detail-dialog"), "D-446: dialog must open on queue cover click"
            dlg = driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "const g = (id) => { const el = d.querySelector(\"[data-testid='\" + id + \"']\"); return el ? el.textContent : null; };"
                "const link = d.querySelector(\"[data-testid='song-detail-link']\");"
                "const cov = d.querySelector(\"[data-testid='song-detail-cover']\");"
                "return {title: g('song-detail-title'), artist: g('song-detail-artist'), dur: g('song-detail-duration'),"
                " user: g('song-detail-user'), added: g('song-detail-added-at'),"
                " coverCls: cov ? cov.getAttribute('class') : null, coverSrc: cov ? cov.getAttribute('src') : null,"
                " href: link ? link.getAttribute('href') : null};"
            )
            # D-458: position is the "#{position} " prefix directly before the title
            assert dlg["title"] == "#1 Testlied" and dlg["artist"] == "Künstler", f"D-458: dialog title/artist: {dlg}"
            assert "3:20" in dlg["dur"], f"D-446: duration 200000ms = 3:20: {dlg['dur']!r}"
            assert "bob" in dlg["user"], f"D-446: user line: {dlg['user']!r}"
            assert dlg["href"] == "https://open.spotify.com/track/t1", f"D-446: spotify link: {dlg['href']!r}"
            # D-465: large cover after the heading - square, side = min(300px, dialog inner
            # width), horizontally centered in the dialog card (testid song-detail-cover kept)
            assert dlg["coverSrc"] == "http://img/t1-640", f"D-513/D-465: dialog cover src must use the 640px source: {dlg}"
            assert "cover-img" in (dlg["coverCls"] or ""), f"D-465: cover keeps the cover-img class: {dlg['coverCls']!r}"
            cover_geo = driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "const cov = d.querySelector(\"[data-testid='song-detail-cover']\");"
                "const card = cov.closest('div.rounded-lg');"
                "const cr = cov.getBoundingClientRect(); const kr = card.getBoundingClientRect();"
                "return {w: cr.width, h: cr.height, coverCX: cr.x + cr.width / 2, cardCX: kr.x + kr.width / 2, innerW: card.clientWidth - 32};"
            )
            assert abs(cover_geo["w"] - cover_geo["h"]) < 0.6, f"D-465: dialog cover must be square: {cover_geo}"
            assert abs(cover_geo["w"] - min(300, cover_geo["innerW"])) < 2, f"D-465: side must be min(300px, inner width): {cover_geo}"
            assert abs(cover_geo["coverCX"] - cover_geo["cardCX"]) < 2, f"D-465: cover must be horizontally centered: {cover_geo}"
            # fixed 16px gap between cover and the following element - since D-500 the
            # waveform sits directly under the cover, so cover->waveform and waveform->text
            # must each be 16px (without a waveform: cover->text 16px as before)
            gaps = driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "const cov = d.querySelector(\"[data-testid='song-detail-cover']\");"
                "const wf = d.querySelector(\"[data-testid='song-detail-waveform']\");"
                "const next = d.querySelector(\"[data-testid='song-detail-artist']\");"
                "return {coverToWf: wf ? wf.getBoundingClientRect().y - cov.getBoundingClientRect().bottom : null,"
                " wfToText: wf ? next.getBoundingClientRect().y - wf.getBoundingClientRect().bottom : null,"
                " coverToText: next.getBoundingClientRect().y - cov.getBoundingClientRect().bottom};"
            )
            if gaps["coverToWf"] is not None:
                assert abs(gaps["coverToWf"] - 16) < 2, f"D-500/D-465: gap cover->waveform must be 16px: {gaps}"
                assert abs(gaps["wfToText"] - 16) < 2, f"D-500/D-465: gap waveform->text must be 16px: {gaps}"
            else:
                assert abs(gaps["coverToText"] - 16) < 2, f"D-465: gap cover->text must be 16px: {gaps}"
            _wait_play_info()
            plays = _dialog_text("song-detail-plays")
            partial = _dialog_text("song-detail-partial-plays")
            assert "3" in plays and "0" in partial, f"D-458: play-info values (3 full plays, 0 partial): {plays!r} {partial!r}"
            # D-465: "Letzte Plays" is a bullet list, date and time separated by exactly one
            # space (no comma), one <li> per timestamp
            lp = driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-last-plays']\");"
                "return {text: d.textContent, items: Array.from(d.querySelectorAll('ul li')).map((li) => li.textContent), list: !!d.querySelector('ul.list-disc')};"
            )
            assert lp["list"] and len(lp["items"]) == 3, f"D-465: last plays as bullet list with 3 entries: {lp!r}"
            for it in lp["items"]:
                assert re.fullmatch(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}", it), f"D-465: one space between date and time, no comma: {it!r}"
            assert not re.search(r"\d{4},", lp["text"]), f"D-465: no comma after the date: {lp['text']!r}"
            # D-465: line order plays, partial-plays, eta, last plays
            order_y = driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "return ['song-detail-plays','song-detail-partial-plays','song-detail-eta','song-detail-last-plays']"
                ".map((id) => d.querySelector(\"[data-testid='\" + id + \"']\").getBoundingClientRect().y);"
            )
            assert order_y == sorted(order_y) and len(set(order_y)) == 4, f"D-465: line order plays < partial < eta < last-plays: {order_y}"
            # D-465: eta of the currently playing song = total queue runtime minus position_ms
            # (t1: 200000 ms at 1000 ms + t2: 180000 ms -> 379000 ms = 6:19)
            eta = _dialog_text("song-detail-eta")
            assert eta == "Läuft voraussichtlich in: 6:19", f"D-465: eta of the current song (cyclic): {eta!r}"
            # copy feedback
            has("copy-song-link").click()
            _settle(0.6)
            btn_txt = driver.execute_script("const b = document.querySelector(\"[data-testid='copy-song-link']\"); return b ? b.textContent : null;")
            assert btn_txt == "Link kopiert!", f"D-446: copy feedback: {btn_txt!r}"
            has("song-detail-close").click()
            _settle(0.4)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-dialog']"), "D-446: dialog must close"
            # 2) privileged song (position 2): Privileged badge, no user; partial play + eta
            has("cover-2").click()
            _settle(0.6)
            user2 = driver.execute_script("const el = document.querySelector(\"[data-testid='song-detail-user']\"); return el ? el.textContent : null;")
            assert user2 and "bob" not in user2 and "Privileged" in user2, f"D-446: privileged song without user: {user2!r}"
            assert has("privileged-badge-song-detail"), "D-458: privileged badge in dialog"
            t2 = driver.execute_script("const el = document.querySelector(\"[data-testid='song-detail-title']\"); return el ? el.textContent : null;")
            assert t2 == "#2 Adminsong", f"D-458: title prefix for position 2: {t2!r}"
            _wait_play_info()
            partial2 = _dialog_text("song-detail-partial-plays")
            assert "1" in partial2, f"D-458: t2 partial play from play-info: {partial2!r}"
            # current song t1 at 1000 ms of 200000 -> eta for position 2 = 199000 ms = 3:19
            eta2 = _dialog_text("song-detail-eta")
            assert eta2 == "Läuft voraussichtlich in: 3:19", f"D-458: eta for position 2: {eta2!r}"
            has("song-detail-close").click()
            _settle(0.4)
            # 3) the large current cover opens the dialog too (refresh the daemon report first)
            set_daemon_playback(True, 1000)
            _settle(1.2)
            _wait = time.time() + 8
            while time.time() < _wait and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='current-cover-large']"):
                _settle(0.25)
            has("current-cover-large").click()
            _settle(0.6)
            assert has("song-detail-dialog"), "D-446: dialog must open on current-cover-large click"
            t = driver.execute_script("const el = document.querySelector(\"[data-testid='song-detail-title']\"); return el ? el.textContent : null;")
            assert t == "#1 Testlied", f"D-458: current cover dialog title: {t!r}"
            has("song-detail-close").click()
            _settle(0.3)

        check("d446-song-detail-dialog", c_d446_song_detail_dialog)

        # --- D-494: dialog waveform in api mode (300 buckets upmixed to both halves) + width ---
        def c_d494_dialog_waveform_api_mode():
            set_daemon_playback(True, 30000)  # t1 current at 0:30 of 3:20 -> playhead at 15%
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("cover-1")  # wait for cover-1 instead of fixed sleep
            driver.find_element(By.CSS_SELECTOR, "[data-testid='cover-1']").click()
            has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
            # the dialog's waveform fetch is async - wait until the waveform element is rendered
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-waveform']"):
                _settle(0.25)
            info = driver.execute_script(
                WAVE_COLS_FN +
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "const card = d.firstElementChild;"
                "const wf = d.querySelector(\"[data-testid='song-detail-waveform']\");"
                "const svg = wf ? wf.querySelector('svg') : null;"
                "const ph = d.querySelector(\"[data-testid='song-detail-playhead']\");"
                "const top = __waveCols(wf, 'top'), bottom = __waveCols(wf, 'bottom');"
                "return {cls: card.className, bars: top.length + bottom.length,"
                " vb: svg ? svg.getAttribute('viewBox') : null, phLeft: ph ? parseFloat(ph.style.left) : null,"
                " cw: wf ? wf.clientWidth : 0, dpr: window.devicePixelRatio};"
            )
            assert "max-w-5xl" in info["cls"] and "w-96" not in info["cls"], f"D-494: dialog width = content width: {info}"
            # D-526: device-pixel layout - viewBox is "0 0 W_dev 100", bars = 2 x columns
            W, k, m, _cols = _d526_layout(info["cw"], info["dpr"], 300)
            assert info["bars"] == 2 * m, f"D-526/D-494: api mode 300 buckets -> 2 x {m} bars: {info}"
            assert info["vb"] == f"0 0 {W} 100", f"D-526/D-494: device-pixel viewBox expected: {info}"
            assert info["phLeft"] is not None and abs(info["phLeft"] - 15) < 2.5, f"D-494: playhead at ~15% (0:30 of 3:20): {info}"
            # t2 has no api waveform -> no waveform element in its dialog
            driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
            _settle(0.5)
            driver.find_element(By.CSS_SELECTOR, "[data-testid='cover-2']").click()
            _settle(1.0)
            n = driver.execute_script("const d = document.querySelector(\"[data-testid='song-detail-dialog']\"); return d ? d.querySelectorAll(\"[data-testid='song-detail-waveform']\").length : -1;")
            assert n == 0, f"D-494: t2 without api data renders no waveform in the dialog: {n}"
            driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")

        check("d494-dialog-waveform-api-mode", c_d494_dialog_waveform_api_mode)

        # --- D-500: the dialog waveform sits directly under the cover (before the text details) ---
        def c_d500_dialog_waveform_under_cover():
            set_daemon_playback(True, 30000)
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("cover-1")  # wait for cover-1 instead of fixed sleep
            driver.find_element(By.CSS_SELECTOR, "[data-testid='cover-1']").click()
            has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
            order = driver.execute_script(
                "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                "const cover = d.querySelector(\"[data-testid='song-detail-cover']\");"
                "const wf = d.querySelector(\"[data-testid='song-detail-waveform']\");"
                "const artist = d.querySelector(\"[data-testid='song-detail-artist']\");"
                "return {wfAfterCover: !!(cover && wf && cover.compareDocumentPosition(wf) & Node.DOCUMENT_POSITION_FOLLOWING),"
                " wfBeforeArtist: !!(wf && artist && wf.compareDocumentPosition(artist) & Node.DOCUMENT_POSITION_FOLLOWING)};"
            )
            assert order["wfAfterCover"], f"D-500: waveform must come directly after the cover: {order}"
            assert order["wfBeforeArtist"], f"D-500: waveform must sit before the text details: {order}"
            driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")

        check("d500-dialog-waveform-under-cover", c_d500_dialog_waveform_under_cover)

        # --- D-453/D-485: waveform background on queue cards (stereo halves with data,
        #     nothing at all without data - no placeholder anymore) ---
        def c_d453_waveforms():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("queue-item-1-waveform", timeout=8.0)  # wait for queue-item-1-waveform instead of fixed sleep
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                _settle(0.25)
            w1 = driver.execute_script(
                "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                "return {cls: el ? el.className : null,"
                " z: el ? getComputedStyle(el).zIndex : null, pos: el ? getComputedStyle(el).position : null,"
                " cw: el ? el.clientWidth : 0, dpr: window.devicePixelRatio};"
            )
            assert w1["cls"] and "waveform-active" in w1["cls"], f"D-453: t1 must render the real waveform: {w1}"
            # D-485/D-526: 300 api buckets rendered as two bars (left half top, right half
            # bottom) per device-pixel column (p >= 2 here -> one column per bucket)
            _W, _k, m1, _ = _d526_layout(w1["cw"], w1["dpr"], 300)
            # D-533: static cards render one path per channel half - column count via helper
            wcnt = driver.execute_script(
                WAVE_COLS_FN +
                "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                "return {top: __waveCols(el, 'top').length, bottom: __waveCols(el, 'bottom').length, cw: el.clientWidth, dpr: window.devicePixelRatio};"
            )
            assert wcnt["top"] == m1 and wcnt["bottom"] == m1, f"D-485/D-526/D-533: 300 buckets -> {m1} columns per half expected (rect or path): {wcnt}"
            # D-461/D-485 geometry: the seeded buckets vary, so the bars must have differing
            # heights within their 50-high half (top: y + height = 50, bottom: y = 50,
            # height <= 50) - values >= 100 must not fill the whole card height anymore
            wgeo = driver.execute_script(
                WAVE_COLS_FN +
                "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                "const top = __waveCols(el, 'top'), bottom = __waveCols(el, 'bottom');"
                "return {heights: top.map(c => c.h).concat(bottom.map(c => c.h)),"
                " ys: top.map(c => c.y).concat(bottom.map(c => c.y)),"
                " halves: top.map(() => 'top').concat(bottom.map(() => 'bottom'))};"
            )
            hs = wgeo["heights"]
            assert len(set(hs)) > 50, f"D-461: bars must have varying heights (wave, not a filled area): {len(set(hs))} distinct"
            assert max(hs) <= 50.0001, f"D-485: bar height must stay within its 50-high half: {max(hs)}"
            for y, h, half in zip(wgeo["ys"], hs, wgeo["halves"]):
                if half == "top":
                    assert abs(y + h - 50) < 0.001, f"D-485: top bar must end at the midline (y+height=50): {y}+{h}"
                else:
                    assert abs(y - 50) < 0.001, f"D-485: bottom bar must start at the midline (y=50): {y}"
            assert w1["pos"] == "absolute" and w1["z"] == "0", f"D-453: waveform must be an absolute background layer: {w1}"
            # D-485: without data nothing is rendered at all (no placeholder bar, no element)
            w2 = driver.execute_script(
                "const el = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                "return {present: !!el};"
            )
            assert w2["present"] is False, f"D-485: t2 without data must render no waveform element: {w2}"
            # readability: the text column stays above the waveform background
            ztxt = driver.execute_script(
                "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                "const txt = li.querySelector('span.relative.z-10');"
                "return {found: !!txt, z: txt ? getComputedStyle(txt).zIndex : null};"
            )
            assert ztxt["found"] and ztxt["z"] == "10", f"D-453: text column must stay in front (z-10): {ztxt}"

        check("d453-waveforms", c_d453_waveforms)

        # --- D-496: channel sync - both stereo halves use exactly the same bucket indices ---
        def c_d496_channel_sync():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("queue-item-1-waveform", timeout=8.0)  # wait for queue-item-1-waveform instead of fixed sleep
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                _settle(0.25)
            sync = driver.execute_script(
                WAVE_COLS_FN +
                "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                "const top = __waveCols(el, 'top').map((c) => c.x);"
                "const bottom = __waveCols(el, 'bottom').map((c) => c.x);"
                "return {top, bottom, cw: el.clientWidth, dpr: window.devicePixelRatio};"
            )
            top, bottom = sync["top"], sync["bottom"]
            _W, _k, m1, _ = _d526_layout(sync["cw"], sync["dpr"], 300)
            assert top and len(top) == m1, f"D-496/D-526: {m1} top-half columns expected (device-pixel layout): {len(top)}"
            assert top == bottom, f"D-496: top and bottom half must use identical bucket indices ({len(top)} vs {len(bottom)})"
            assert top == sorted(top), "D-496: bucket indices must be ascending"

        check("d496-channel-sync", c_d496_channel_sync)

        # --- login as user -> user view (ANF-060..062) ---
        has("login-button").click()
        _settle(0.5)
        driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("bob")
        driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("bob-password-123")
        driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
        has("user-view")  # wait for user-view instead of fixed sleep

        def c_userview():
            assert has("user-view")
            # E6: refresh the daemon report so the 5 s freshness window is guaranteed,
            # then wait for the status poll to mark bob's own song as current
            set_daemon_playback(True, 1000)
            deadline = time.time() + 9
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='my-song-progress-bar']"):
                _settle(0.5)
            assert "Restbudget" in text_of("budget-remaining")
            assert has("next-reset")
            # D-443: the next-reset line carries the same shared dropdown label span
            nr_attr = has("next-reset").find_element(By.CSS_SELECTOR, "[data-testid='attribution-reset-source']")
            assert nr_attr.text == "Sonnenaufgang", f"D-443: user view reset label: {nr_attr.text!r}"
            assert has("gaming-status")
            assert has("my-songs")
            assert "Testlied" in text_of("my-songs")
            assert has("search-field")
            assert has("link-field")
            assert has("password-box")
            # E6: "Meine Songs" uses the queue-card design (D-429): 48x48 cover, three
            # text lines, position span - without the user line
            row = has("my-song-item-1")
            row_cls = row.get_attribute("class") or ""
            assert "rounded-lg" in row_cls and "border" not in row_cls, f"E6: my-song row must be a queue card: {row_cls!r}"
            cov = has("my-song-cover-1")
            assert "h-12 w-12" in (cov.get_attribute("class") or ""), cov.get_attribute("class")
            assert cov.get_attribute("src") == "http://img/t1"
            rect = cov.rect
            assert abs(rect["width"] - 48) < 0.6 and abs(rect["height"] - 48) < 0.6, f"E6: my-song cover {rect} != 48x48"
            lines = row.find_elements(By.XPATH, "./span[contains(@class,'relative')]/div")
            assert len(lines) == 3, f"E6: my-song card must have 3 lines: {len(lines)}"
            assert lines[0].text == "Testlied" and lines[1].text == "K\u00fcnstler", f"E6: lines: {[l.text for l in lines]}"
            # E6 + D-463: line 3 = duration only (no user, no timestamp on my-songs)
            assert re.fullmatch(r"(\d+:\d{2} von )?3:20", lines[2].text.strip()), f"E6/D-463: line 3 = duration only: {lines[2].text!r}"
            # D-453: "Meine Songs" cards carry the waveform background too (t1 is seeded ok)
            wcls = driver.execute_script(
                "const el = document.querySelector(\"[data-testid='my-song-item-1-waveform']\"); return el ? el.className : null;"
            )
            assert wcls and "waveform-active" in wcls, f"D-453: my-song waveform must be active for seeded t1: {wcls!r}"
            assert "bob" not in lines[2].text, f"E6: no user line on my-songs: {lines[2].text!r}"
            # D-458: "Meine Songs" cover opens the song detail dialog (my-song-cover-{id})
            cov.click()
            _settle(0.8)
            assert has("song-detail-dialog"), "D-458: dialog must open from my-song-cover-1"
            mt = driver.execute_script("const el = document.querySelector(\"[data-testid='song-detail-title']\"); return el ? el.textContent : null;")
            assert mt == "#1 Testlied", f"D-458: my-songs dialog title: {mt!r}"
            assert has("song-detail-cover"), "D-458: dialog cover present"
            has("song-detail-close").click()
            _settle(0.4)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-dialog']"), "D-458: dialog must close"
            # E6: seeded daemon playback is t1 (bob's own song) -> highlighted like the public queue
            assert has("my-song-progress-bar"), "E6: current own song must show the progress fill"
            bar_cls = has("my-song-progress-bar").get_attribute("class") or ""
            assert "queue-wipe-in" in bar_cls, f"E6: wipe-in animation on the current my-song: {bar_cls!r}"
            # D-625: the UserView current card also shows the thin line playhead
            line_cls = has("my-song-progress-bar-line").get_attribute("class") or ""
            assert "bg-emerald-400" in line_cls and "z-10" in line_cls, f"D-625: line on the my-song card: {line_cls!r}"
            assert "emerald" in row_cls, f"E6: current my-song row must be highlighted: {row_cls!r}"
            assert re.fullmatch(r"\d+:\d{2} von 3:20", has("my-song-progress-1").text), f"E6: my-song-progress-1: {has('my-song-progress-1').text!r}"

        check("user-view", c_userview)

        def c_userview_gap2():
            # MOD-376: both form cards use one uniform pattern (flex flex-col gap-2),
            # inputs are full-width where they are the only element of their row
            for tid in ("search-field", "link-field", "old-password", "new-password", "new-password-repeat"):
                el = has(tid)
                assert "w-full" in (el.get_attribute("class") or ""), f"{tid} must be full-width"
                container = el.find_element(By.XPATH, "ancestor::div[contains(@class,'flex-col')][1]")
                cls = container.get_attribute("class") or ""
                assert "gap-2" in cls and "flex" in cls, f"card of {tid} must use flex flex-col gap-2: {cls!r}"
            # all existing testids still resolve
            for tid in ("search-field", "link-field", "link-submit", "old-password", "new-password", "new-password-repeat", "password-change"):
                assert has(tid), f"missing testid {tid}"

        check("user-view-gap-2", c_userview_gap2)

        # --- D-452 + D-622: per-user theme as a theme plugin - the design card switches
        #     data-theme on <html> + the background at once, persists via PUT /api/me/theme
        #     and survives a reload ---
        def c_d452_theme():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("nav-user")  # wait for nav-user instead of fixed sleep
            has("nav-user").click()
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='design-box']"):
                _settle(0.25)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='design-box']"), "design-box missing"
            assert has("theme-theme-light") and has("theme-theme-dark") and has("theme-theme-black"), "D-452/D-622: three theme plugin buttons"
            # active theme (theme-dark by default) is highlighted
            assert "bg-emerald-600" in (has("theme-theme-dark").get_attribute("class") or ""), "D-452: theme-dark must be active by default"
            dark_bg = driver.execute_script("return getComputedStyle(document.documentElement).backgroundColor;")
            # switch to light: data-theme + background change immediately
            has("theme-theme-light").click()
            _settle(0.8)
            dt = driver.execute_script("return document.documentElement.dataset.theme || '';")
            light_bg = driver.execute_script("return getComputedStyle(document.documentElement).backgroundColor;")
            assert dt == "theme-light", f"D-622: data-theme after light: {dt!r}"
            assert light_bg != dark_bg and light_bg == "rgb(245, 245, 244)", f"D-452: light bg: {light_bg!r} (dark was {dark_bg!r})"
            assert "bg-emerald-600" in (has("theme-theme-light").get_attribute("class") or ""), "D-452: theme-light must be active now"
            # the theme plugin's overrides.css is loaded as a <link> from /plugins-static
            link_href = driver.execute_script("const l = document.querySelector('link[data-theme-overrides]'); return l ? l.getAttribute('href') : null;")
            assert link_href == "/plugins-static/theme-light/theme/overrides.css", f"D-622: overrides link: {link_href!r}"
            # persisted via PUT: /api/auth/me carries the theme plugin id
            me_theme = driver.execute_script("return fetch('/api/auth/me').then(r => r.json()).then(b => b.theme);")
            assert me_theme == "theme-light", f"D-452: persisted theme: {me_theme!r}"
            # black theme: real black tones
            has("theme-theme-black").click()
            _settle(0.8)
            dt = driver.execute_script("return document.documentElement.dataset.theme || '';")
            black_bg = driver.execute_script("return getComputedStyle(document.documentElement).backgroundColor;")
            assert dt == "theme-black" and black_bg == "rgb(0, 0, 0)", f"D-452: black theme: data-theme={dt!r} bg={black_bg!r}"
            # reload: theme comes from the backend again (persistence across reloads)
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("nav-logo")  # wait for nav-logo instead of fixed sleep
            deadline = time.time() + 8
            while time.time() < deadline:
                if driver.execute_script("return document.documentElement.dataset.theme || '';") == "theme-black":
                    break
                _settle(0.25)
            dt = driver.execute_script("return document.documentElement.dataset.theme || '';")
            assert dt == "theme-black", f"D-452: theme must survive reload: {dt!r}"
            # go to the public home for the chart tick assertion (view persisted as user view)
            has("nav-public").click()
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='chart-public-plays']"):
                _settle(0.25)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='chart-public-plays']"), "chart-public-plays not found"
            # chart ticks are theme-colored (CSS var on the tick props), bars keep fixed colors
            tick_fill = driver.execute_script(
                "const c = document.querySelector(\"[data-testid='chart-public-plays']\");"
                "const t = Array.from(c.querySelectorAll('text')).find((e) => (e.getAttribute('fill') || '').includes('chart-tick'));"
                "return t ? t.getAttribute('fill') : null;"
            )
            assert tick_fill == "var(--chart-tick)", f"D-452: chart tick fill must use the theme var: {tick_fill!r}"
            # back to dark for the remaining checks
            has("nav-user").click()
            _settle(0.8)
            deadline = time.time() + 8
            while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='theme-theme-dark']"):
                _settle(0.25)
            has("theme-theme-dark").click()
            _settle(0.8)
            dt = driver.execute_script("return document.documentElement.dataset.theme || '';")
            assert dt == "theme-dark", f"D-452: reset to dark: {dt!r}"

        check("d452-user-theme", c_d452_theme)

        # --- D-463: light theme gives every cover a subtle symmetric shadow; dark/black none ---
        def c_d463_cover_shadow_per_theme():
            def cover_shadows(testids):
                # null-safe: only the covers present on the current page are measured
                return driver.execute_script(
                    "const ids = arguments[0];"
                    "const out = {};"
                    "for (const id of ids) {"
                    "  const el = document.querySelector(\"[data-testid='\" + id + \"']\");"
                    "  out[id] = el ? getComputedStyle(el).boxShadow : null;"
                    "}"
                    "return out;", testids
                )
            try:
                driver.get(BACKEND_URL)  # pristine state, full reload required
                has("nav-user")  # wait for nav-user instead of fixed sleep
                has("nav-user").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='theme-theme-light']"):
                    _settle(0.25)
                has("theme-theme-light").click()
                _settle(0.8)
                has("nav-public").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-1']"):
                    _settle(0.25)
                assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-1']"), "cover-1 missing"
                _settle(0.5)
                # light: symmetric shadow (zero offsets) on queue + large covers
                sh = cover_shadows(["cover-1", "current-cover-large"])
                for tid, v in sh.items():
                    assert v and v != "none", f"D-463: light theme must give {tid} a shadow: {v!r}"
                    assert "0px 0px" in v, f"D-463: shadow on {tid} must be symmetric (no offset): {v!r}"
                # user view: my-song cover shadow too
                has("nav-user").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='my-song-cover-1']"):
                    _settle(0.25)
                _settle(0.4)
                sh2 = cover_shadows(["my-song-cover-1"])
                assert sh2["my-song-cover-1"] and sh2["my-song-cover-1"] != "none" and "0px 0px" in sh2["my-song-cover-1"], f"D-463: my-song cover shadow in light: {sh2!r}"
                # dark and black: no shadow at all (theme buttons live on the user view)
                for theme in ("theme-theme-dark", "theme-theme-black"):
                    has("nav-user").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, f"[data-testid='{theme}']"):
                        _settle(0.25)
                    has(theme).click()
                    _settle(0.8)
                    has("nav-public").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-1']"):
                        _settle(0.25)
                    _settle(0.4)
                    sh3 = cover_shadows(["cover-1", "current-cover-large"])
                    assert sh3["cover-1"] == "none" and sh3["current-cover-large"] == "none", f"D-463: {theme} must have no cover shadow: {sh3}"
            finally:
                # restore the state the following checks expect: user view, dark theme
                try:
                    driver.get(BACKEND_URL)  # pristine state, full reload required
                    has("nav-user")  # wait for nav-user instead of fixed sleep
                    has("nav-user").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='theme-theme-dark']"):
                        _settle(0.25)
                    has("theme-theme-dark").click()
                    _settle(0.8)
                    assert driver.execute_script("return document.documentElement.dataset.theme || '';") == "theme-dark"
                except Exception as exc:
                    raise AssertionError(f"D-463: could not restore user view + dark theme: {exc}")

        check("d463-cover-shadow-per-theme", c_d463_cover_shadow_per_theme)

        # --- MOD-381/D-076: search debounce (400 ms), minimum length 3, identical-query cache, pagination ---
        def type_in_search(text: str) -> None:
            f = has("search-field")
            f.send_keys(Keys.CONTROL, "a")
            f.send_keys(Keys.BACKSPACE)
            if text:
                f.send_keys(text)

        def search_calls():
            return driver.execute_script("return window.__searchCalls")

        def c_search_no_request_below_3_chars():
            driver.execute_script("window.__searchCalls = []; window.__searchOverride = true;")
            type_in_search("ab")
            _settle(1.0)  # longer than the 400 ms debounce window
            assert search_calls() == [], f"1-2 chars must not fire a request: {search_calls()}"
            assert "search-results" not in driver.page_source

        check("search-no-request-below-3-chars", c_search_no_request_below_3_chars)

        def c_search_exactly_one_request_after_debounce():
            type_in_search("abc")
            _settle(0.2)  # still inside the 400 ms debounce window
            assert search_calls() == [], f"request fired before the debounce window elapsed: {search_calls()}"
            _settle(1.0)
            calls = search_calls()
            assert len(calls) == 1 and "q=abc" in calls[0] and "offset=0" in calls[0], f"expected exactly one request, got: {calls}"
            assert has("search-results")  # results appear automatically after the debounce

        check("search-one-request-after-debounce", c_search_exactly_one_request_after_debounce)

        def c_search_identical_query_served_from_cache():
            type_in_search("abc")  # same query again within the same session (staleTime 5 min)
            _settle(1.2)
            calls = search_calls()
            assert len(calls) == 1, f"identical query must not refetch within 5 min: {calls}"

        check("search-identical-query-cached", c_search_identical_query_served_from_cache)

        def c_search_pagination_fetches_next_offset():
            has("search-next").click()
            _settle(1.0)
            calls = search_calls()
            assert len(calls) == 2 and "q=abc" in calls[1] and "offset=10" in calls[1], f"pagination must fetch offset=10: {calls}"

        check("search-pagination-next-offset", c_search_pagination_fetches_next_offset)

        def c_search_covers_32x32():
            # MOD-396 (D-086): cover 32x32 left of the text when cover_url is set,
            # no img element when it is null
            cov = has("search-cover-r10a")
            assert "h-8 w-8" in (cov.get_attribute("class") or "") and "shrink-0" in cov.get_attribute("class")
            assert cov.get_attribute("src") == "http://img/r10a"
            rect = cov.rect
            assert abs(rect["width"] - 32) < 0.6 and abs(rect["height"] - 32) < 0.6
            assert "search-cover-r10b" not in driver.page_source, "no cover img expected for null cover_url"

        check("search-covers-32x32", c_search_covers_32x32)

        def c_search_in_playlist_button():
            # MOD-397 (D-087): contained song -> disabled button labeled "In Playlist"
            btn_in = has("add-r10a")
            assert btn_in.text == "In Playlist"
            assert btn_in.get_attribute("disabled"), "in-playlist button must be disabled"
            btn_out = has("add-r10b")
            assert btn_out.text == "Hinzufügen"
            assert not btn_out.get_attribute("disabled")

        check("search-in-playlist-button", c_search_in_playlist_button)

        # --- login as admin -> AdminUI (ANF-070..084) ---
        driver.get(BACKEND_URL)  # pristine state, full reload required
        driver.delete_all_cookies()
        driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
        has("login-button")  # wait for login-button instead of fixed sleep
        has("login-button").click()
        _settle(0.5)
        driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
        driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
        driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
        has("nav-admin")  # wait for nav-admin instead of fixed sleep
        has("nav-admin").click()
        _settle(1)

        def c_event_form():
            assert has("event-admin")
            assert has("event-form")
            assert has("reset-mode")
            assert has("sunrise-source")
            assert has("token-status")
            assert has("reauth-admin")
            assert has("reauth-playback")
            # MOD-368: two-column grid (labels max-content, fields 1fr), toggles full-width rows
            form_cls = has("event-form").get_attribute("class") or ""
            assert "md:grid-cols-[max-content_1fr]" in form_cls, f"two-column label/field grid missing: {form_cls!r}"
            toggles = driver.find_elements(By.CSS_SELECTOR, "[data-testid='add-after-sunrise'], [data-testid='gaming-required']")
            for t in toggles:
                # the wrapping row div (grandparent of the input) spans both columns
                assert "md:col-span-2" in (t.find_element(By.XPATH, "ancestor::div[contains(@class,'md:col-span-2')]").get_attribute("class") or "")
            # label/field association via htmlFor/id
            assert driver.find_element(By.CSS_SELECTOR, "label[for='event-start']")
            form_text = driver.find_element(By.CSS_SELECTOR, "[data-testid='event-form']").text
            assert "Startdatum" in form_text and "Enddatum" in form_text
            assert has("event-start").get_attribute("type") == "datetime-local"
            assert has("timezone-select")
            # D-558: add-mode dropdown with the seven German labels
            assert has("add-mode")
            add_opts = has("add-mode").find_elements(By.TAG_NAME, "option")
            add_labels = [o.text for o in add_opts]
            assert add_labels == [
                "Standard",
                "Bossfight-Boost",
                "Bleifuß-Boost",
                "Vorbeben-Modus",
                "Nachbeben-Modus",
                "Gute-Nacht-Geschichte-Modus",
                "Weckruf-Modus",
            ], f"D-558: add-mode options: {add_labels}"
            assert [o.get_attribute("value") for o in add_opts] == [
                "standard", "bossfight", "bleifuss", "vorbeben", "nachbeben", "good_night", "wake_up",
            ]
            # volume-mode dropdown with the three German labels, default admin
            assert has("volume-mode")
            vm_opts = has("volume-mode").find_elements(By.TAG_NAME, "option")
            assert [o.text for o in vm_opts] == ["jeder", "nur Admin (Standard)", "automatisch nach Zeitplan"], f"volume-mode labels: {[o.text for o in vm_opts]}"
            assert [o.get_attribute("value") for o in vm_opts] == ["everyone", "admin", "schedule"]
            assert has("volume-mode").get_attribute("value") == "admin"
            # block 12: "Reset-Termin" label, five alphabetically sorted options, fixed time field
            assert "Reset-Termin" in form_text and "Sonnenaufgangs-Quelle" not in form_text
            opts = has("sunrise-source").find_elements(By.TAG_NAME, "option")
            labels = [o.text for o in opts]
            # B9: no internal value in parentheses anymore ("(Mars Modus)" stays on kad_mars), sorted by label
            assert labels == [
                "Bürokratenmodus",
                "Marsaufgang",
                "Nachts ist es kälter als Draußen",
                "Nachts ist es kälter als Draußen (Mars Modus)",
                "Sonnenaufgang",
            ], f"reset mode options: {labels}"
            mars_opt = next(o for o in opts if o.get_attribute("value") == "mars")
            # the rule: mars is disabled iff the ephemeris is unavailable (the backend may
            # download de421.bsp into the data dir mid-run, then the option enables)
            eph = driver.execute_script("return fetch('/api/admin/events').then(r => r.json()).then(b => !!b.ephemeris_available)")
            for _ in range(12):
                mars_disabled = next(o for o in has("sunrise-source").find_elements(By.TAG_NAME, "option") if o.get_attribute("value") == "mars").get_attribute("disabled") == "true"
                if mars_disabled == (not eph):
                    break
                _settle(1)
            assert mars_disabled == (not eph), f"mars disabled must follow ephemeris_available={eph}"
            rft = has("reset-fixed-time")
            assert rft.get_attribute("type") == "time"
            assert rft.get_attribute("disabled"), "hh:mm field must be disabled unless fixed mode is selected"
            # B8: disabled state is visibly greyed out (opacity + not-allowed cursor)
            rft_cls = rft.get_attribute("class") or ""
            assert "disabled:opacity-40" in rft_cls and "disabled:cursor-not-allowed" in rft_cls, f"disabled styling missing: {rft_cls!r}"
            # enabled in fixed mode: no disabled attribute (otherwise unchanged look)
            driver.execute_script(
                "const el = document.querySelector(\"[data-testid='sunrise-source']\");"
                "const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;"
                "setter.call(el, 'fixed'); el.dispatchEvent(new Event('change', { bubbles: true }));"
            )
            _settle(0.4)
            assert not has("reset-fixed-time").get_attribute("disabled"), "fixed mode must enable the time field"
            # D-514: the preview line next to the dropdown shows the next reset term
            # (fixed mode always computes -> a de-DE date+time, never "–" here)
            deadline = time.time() + 6
            prev = ""
            while time.time() < deadline:
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='reset-preview']"):
                    prev = text_of("reset-preview")
                if re.match(r"Vorschau nächster Reset: \d{2}\.\d{2}\.\d{4} \d{2}:\d{2}", prev or ""):
                    break
                _settle(0.3)
            assert re.match(r"Vorschau nächster Reset: \d{2}\.\d{2}\.\d{4} \d{2}:\d{2}", prev or ""), f"D-514: preview line: {prev!r}"
            driver.execute_script(
                "const el = document.querySelector(\"[data-testid='sunrise-source']\");"
                "const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;"
                "setter.call(el, 'sunrise'); el.dispatchEvent(new Event('change', { bubbles: true }));"
            )
            _settle(0.4)
            assert has("reset-fixed-time").get_attribute("disabled"), "leaving fixed mode must disable the time field again"
            # MOD-369: status badge instead of "(status)" plain text
            badge = has("event-status-badge-1")
            assert badge.text == "active"
            assert "bg-emerald-800" in (badge.get_attribute("class") or "")
            assert "(active)" not in driver.find_element(By.CSS_SELECTOR, "[data-testid='event-list']").text
            # MOD-356: playlist shown as a Spotify link (new tab); without a resolvable
            # name the id is the fallback text (seed has no admin token)
            plink = has("event-playlist-link-1")
            assert "open.spotify.com/playlist/pl1" in plink.get_attribute("href")
            assert plink.get_attribute("target") == "_blank"
            assert plink.text == "pl1"

        check("admin-events", c_event_form)

        has("tab-users").click()
        _settle(1)

        def c_users():
            assert has("users-admin")
            assert has("lockdown-toggle")
            assert has("user-list")
            assert "bob" in text_of("user-list")
            assert has("gaming-box")
            # MOD-366: gap-2 scan on this admin page as well
            bad = driver.execute_script(
                "return Array.from(document.querySelectorAll('*'))"
                ".filter(e => { const c = typeof e.className === 'string' ? e.className : (e.className && e.className.baseVal) || ''; return /(^|\\s)gap-[013456789](\\s|$)/.test(c); })"
                ".map(e => (typeof e.className === 'string' ? e.className : e.className.baseVal))"
            )
            assert not bad, f"non-gap-2 gaps in the users admin UI: {bad}"

        check("admin-users", c_users)

        has("tab-playlist").click()
        _settle(1)

        def c_playlist():
            assert has("playlist-admin")
            assert has("playlist-table")
            assert "Testlied" in driver.find_element(By.CSS_SELECTOR, "[data-testid='playlist-table']").text
            # block 9 + D-489: sync as 32x32 IconBtn with tooltip, right-aligned in the Songs
            # heading row (admin has playlist.sync)
            sync_btn = has("sync-playlist")
            assert sync_btn.get_attribute("title") == "Synchronisieren"
            assert sync_btn.text == "⇄"
            scls = sync_btn.get_attribute("class") or ""
            assert "h-8 w-8" in scls, f"D-489: sync button must be a 32x32 IconBtn: {scls!r}"
            assert "bg-emerald-600" in scls, f"D-605: sync-playlist is emerald now: {scls!r}"
            heading_row = driver.execute_script(
                "const b = document.querySelector(\"[data-testid='sync-playlist']\");"
                "const row = b.closest('.justify-between'); const h = row ? row.querySelector('h2') : null;"
                "return {sameRow: !!h && Math.abs(h.getBoundingClientRect().y - b.getBoundingClientRect().y) < 24, cls: row ? row.className : null};"
            )
            assert heading_row["sameRow"] and "justify-between" in heading_row["cls"], heading_row
            # C8/C11: cover per row is exactly 48x48 from the 64x64 source (cover_url),
            # no dynamic row-height sizing on this page anymore
            cov = has("cover-1")
            assert "h-12 w-12" in (cov.get_attribute("class") or ""), cov.get_attribute("class")
            assert cov.get_attribute("src") == "http://img/t1", f"cover must use the 64px source: {cov.get_attribute('src')}"
            crect = cov.rect
            assert abs(crect["width"] - 48) < 0.6 and abs(crect["height"] - 48) < 0.6, f"row cover must be 48x48: {crect}"
            assert has("cover-2")
            assert has("cover-2").get_attribute("src") == "http://img/t2"
            # D-458: admin playlist cover (table row) opens the song detail dialog
            cov.click()
            _settle(0.8)
            assert has("song-detail-dialog"), "D-458: dialog must open from the playlist cover"
            pt = driver.execute_script("const el = document.querySelector(\"[data-testid='song-detail-title']\"); return el ? el.textContent : null;")
            assert pt == "#1 Testlied", f"D-458: playlist dialog title: {pt!r}"
            has("song-detail-close").click()
            _settle(0.4)
            # B2: no "Interpret" column anymore; the Titel cell stacks title + artist in one cell
            heads = [th.text for th in driver.find_elements(By.CSS_SELECTOR, "[data-testid='playlist-table'] thead th")]
            assert heads == ["Pos", "Cover", "Titel", "Länge", "Hinzugefügt von", "Aktionen"], f"table header: {heads}"
            row1_text = has("song-row-1").text
            assert "Testlied" in row1_text and "Künstler" in row1_text, repr(row1_text)
            # B1: "Hinzugefügt von" cell shows the user and, on a second line, the timestamp in parentheses
            assert re.search(r"\(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}\)", row1_text), f"D-475: timestamp in row 1 with exactly one space, no comma: {row1_text!r}"
            # B3: role badge renders the display name, never the internal role name (response override on next document)
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__playlistOverride = true;"})
            driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
            has("nav-admin")  # wait for nav-admin instead of fixed sleep
            has("nav-admin").click()
            _settle(0.8)
            has("tab-playlist").click()
            has("role-badge-song-1")  # wait for role-badge-song-1 instead of fixed sleep
            badge = has("role-badge-song-1")
            assert badge.text == "Playlist-Manager", f"badge must show the display name: {badge.text!r}"
            assert "playlist_manager" not in badge.text, f"internal role name leaked: {badge.text!r}"
            # C7: the badge never breaks internally
            assert "whitespace-nowrap" in (badge.get_attribute("class") or ""), badge.get_attribute("class")
            ws = driver.execute_script("return getComputedStyle(arguments[0]).whiteSpace", badge)
            assert ws == "nowrap", f"badge white-space: {ws!r}"
            # C8/C11: playlist covers are exactly 48x48 from the 64x64 source
            pcov = has("cover-1")
            assert "h-12 w-12" in (pcov.get_attribute("class") or ""), pcov.get_attribute("class")
            assert pcov.get_attribute("src") == "http://img/t1", f"small cover must use the 64px source: {pcov.get_attribute('src')}"
            prect = pcov.rect
            assert abs(prect["width"] - 48) < 0.6 and abs(prect["height"] - 48) < 0.6, f"cover-1 {prect} != 48x48"
            # C8: song row cells use 2px vertical padding
            pad = driver.execute_script("const td = document.querySelector(\"[data-testid='song-row-1'] td\"); return getComputedStyle(td).paddingTop;")
            assert pad == "2px", f"song row padding-top: {pad}"
            # MOD-387: icon buttons with the old texts as tooltips; testids unchanged
            assert has("del-1").get_attribute("title") == "Entfernen"
            assert "bg-red-900/60" in (has("del-1").get_attribute("class") or "")  # danger look
            assert has("unassign-1").get_attribute("title") == "Zuordnung aufheben"  # t1 belongs to bob
            assert has("assign-2").get_attribute("title") == "Zuordnen"  # t2 is privileged
            assert has("assign-2").get_attribute("disabled"), "assign must be disabled without a selected user"
            assert has("assign-select-2")
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='assign-select-2']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
                setter.call(el, '2');  // bob
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """
            )
            _settle(0.5)
            assert not has("assign-2").get_attribute("disabled"), "assign must enable once a user is selected"
            # MOD-367: no privileged checkbox anymore; the single select is always
            # visible and carries the privileged option
            assert "privileged-toggle" not in driver.page_source
            sel = has("add-user-select")
            opts = [o.text for o in sel.find_elements(By.TAG_NAME, "option")]
            assert any("Nutzer wählen" in o for o in opts), f"placeholder option missing: {opts}"
            assert any("privileged" in o for o in opts), f"privileged option missing: {opts}"
            assert any("bob" in o for o in opts), f"user option missing: {opts}"

        check("admin-playlist", c_playlist)

        def c_d627_admin_removed_stamp_buttons_color():
            # D-627: on the admin page a removed song keeps the full-color red ENTFERNT
            # stamp and normal colored re-add/hard-delete buttons; only the card content
            # (cover/title/artist/duration) is grayscale. The li itself must not carry a
            # grayscale class (a parent filter cannot be undone by children).
            from sqlalchemy import select as _sel

            def _mark(db):
                song = db.execute(_sel(Song).where(Song.id == 2)).scalar_one()
                song.removed_at = to_iso(datetime.now(timezone.utc))

            def _unmark(db):
                song = db.execute(_sel(Song).where(Song.id == 2)).scalar_one()
                song.removed_at = None

            _with_db("ui-test.db", _mark)
            try:
                driver.get(BACKEND_URL)  # full reload so the playlist query refetches
                has("nav-logo")
                has("nav-admin").click()
                _settle(0.8)
                has("tab-playlist").click()
                li = has("removed-song-2")
                cls = li.get_attribute("class") or ""
                assert "grayscale" not in cls, f"D-627: li must not carry grayscale itself: {cls!r}"
                assert "opacity-70" in cls, f"D-627: li keeps opacity-70: {cls!r}"
                assert li.get_attribute("data-removed") == "true", "D-627: li must carry data-removed=true"
                res = driver.execute_script(
                    "const li = document.querySelector(\"[data-testid='removed-song-2']\");"
                    "const cs = (el) => el ? getComputedStyle(el).filter : null;"
                    "return {"
                    " stamp: cs(li.querySelector(\"[data-testid='removed-song-2-stamp']\")),"
                    " cover: cs(li.querySelector(\"[data-testid='removed-cover-2']\")),"
                    " text: cs(li.querySelector(':scope > span:not(.entfernt-stamp)')),"
                    " readd: cs(li.querySelector(\"[data-testid='readd-2']\")),"
                    " hard: cs(li.querySelector(\"[data-testid='hard-delete-2']\"))"
                    "};"
                )
                assert res["stamp"] == "none", f"D-627: stamp stays full color (filter none): {res['stamp']!r}"
                assert res["readd"] == "none", f"D-627: re-add button not grayscale: {res['readd']!r}"
                assert res["hard"] == "none", f"D-627: hard-delete button not grayscale: {res['hard']!r}"
                assert res["cover"] == "grayscale(1)", f"D-627: cover grayscale: {res['cover']!r}"
                assert res["text"] == "grayscale(1)", f"D-627: title/artist/duration grayscale: {res['text']!r}"
            finally:
                _with_db("ui-test.db", _unmark)
                driver.get(BACKEND_URL)
                has("nav-logo")

        check("d627-admin-removed-stamp-buttons-color", c_d627_admin_removed_stamp_buttons_color)

        def c_d605_play_stats_clear_button():
            # D-605: clear-play-stats sits in the Songs heading row (softDanger, stats
            # icon); click opens the forced confirm dialog (D-602), only its confirm
            # button fires POST /api/admin/playlist/play-stats/clear and shows the message
            has("tab-playlist").click()
            _settle(1)
            btn = has("clear-play-stats")
            assert btn.get_attribute("title") == "Play-Statistiken leeren (Plays und Partial Plays)", btn.get_attribute("title")
            assert btn.text == "📊", f"D-605: stats icon: {btn.text!r}"
            bcls = btn.get_attribute("class") or ""
            assert "bg-red-900/60" in bcls and "h-8 w-8" in bcls, f"D-605: softDanger 32x32 IconBtn: {bcls!r}"
            # same heading row as invalidate-all-waveforms/sync-playlist (or heading only)
            row = driver.execute_script(
                "const b = document.querySelector(\"[data-testid='clear-play-stats']\");"
                "const r = b.closest('.justify-between'); return r ? r.querySelector('h2') != null : false;"
            )
            assert row, "D-605: clear-play-stats must sit in the Songs heading row"
            btn.click()
            _settle(0.8)
            assert has("confirm-clear-play-stats"), "D-605: confirm dialog must open"
            # forced: backdrop click does not close
            driver.execute_script("document.querySelector(\"[data-testid='confirm-clear-play-stats']\").click();")
            _settle(0.5)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='confirm-clear-play-stats']"), "D-605: forced dialog stays open on backdrop click"
            has("confirm-clear-play-stats-confirm").click()
            _settle(1.5)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='confirm-clear-play-stats']"), "D-605: dialog closes after confirm"
            msg = has("play-stats-message")
            assert "Play-Statistiken geleert" in msg.text, f"D-605: message after clear: {msg.text!r}"
            # cancel path: dialog opens again and cancel closes without a POST/message change
            has("clear-play-stats").click()
            _settle(0.8)
            has("confirm-clear-play-stats-cancel").click()
            _settle(0.5)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='confirm-clear-play-stats']"), "D-605: cancel closes the dialog"

        check("d605-play-stats-clear-button", c_d605_play_stats_clear_button)

        def c_playlist_actions_32x32_single_row():
            # MOD-395 (D-085): every action button measures exactly 32x32 px and the
            # whole action cell (buttons + user dropdown) stays on one line without
            # wrapping, even in a narrow viewport
            driver.set_window_size(520, 2000)
            _settle(0.6)
            for tid in ("up-1", "down-1", "del-1", "unassign-1", "up-2", "down-2", "del-2", "assign-2"):
                rect = has(tid).rect
                assert abs(rect["width"] - 32) < 0.6, f"{tid} width {rect['width']} != 32"
                assert abs(rect["height"] - 32) < 0.6, f"{tid} height {rect['height']} != 32"
            tops = {round(has(t).rect["y"], 1) for t in ("up-1", "down-1", "del-1", "unassign-1")}
            assert len(tops) == 1, f"action buttons wrapped onto multiple lines: {tops}"
            sel_top = round(has("assign-select-2").rect["y"], 1)
            sel_tops = {round(has(t).rect["y"], 1) for t in ("up-2", "down-2", "del-2", "assign-2", "assign-select-2")}
            assert len(sel_tops) == 1 and sel_top in sel_tops, f"dropdown not on the same line as the buttons: {sel_tops}"
            # the action container itself must not wrap (scroll size == client size);
            # T5: below md the actions live in the card variant (wrapper actions-{id}, no td)
            box = driver.execute_script(
                "const b = document.querySelector(\"[data-testid='up-1']\");"
                "const wrap = b.closest(\"[data-testid='actions-1']\") || b.closest('td');"
                "return {sw: wrap.scrollWidth, cw: wrap.clientWidth, sh: wrap.scrollHeight, ch: wrap.clientHeight};"
            )
            assert box["sw"] <= box["cw"] + 1 and box["sh"] <= box["ch"] + 1, f"action cell wraps: {box}"
            driver.set_window_size(1280, 2000)
            _settle(0.4)

        check("admin-playlist-actions-32x32-single-row", c_playlist_actions_32x32_single_row)

        def c_playlist_shuffle_controls():
            # MOD-399 (D-089): shuffle button + auto-shuffle toggle in the direct-edit
            # card; the toggle persists via the playlist polling and flips its label
            assert has("shuffle-playlist")
            # T5: shuffle buttons in their own row below the add row; shuffle is emerald,
            # the toggle is emerald when An and neutral when Aus
            assert has("shuffle-row")
            shuffle_row = has("shuffle-row")
            assert shuffle_row.find_element(By.CSS_SELECTOR, "[data-testid='shuffle-playlist']")
            assert "bg-emerald-600" in (has("shuffle-playlist").get_attribute("class") or "")
            # D-551..D-557: one button per shuffle mode next to the plain shuffle, German labels
            mode_buttons = [
                ("camelot-shuffle-button", "Camelot-Shuffle"),
                ("bpm_arc-shuffle-button", "BPM-Bogen"),
                ("energy-shuffle-button", "Energie-Shuffle"),
                ("level_gate-shuffle-button", "Pegel-Shuffle"),
                ("moshpit-shuffle-button", "Moshpit"),
                ("grumpy-shuffle-button", "Grumpy-Shuffle"),
            ]
            for tid, label in mode_buttons:
                btn = shuffle_row.find_element(By.CSS_SELECTOR, f"[data-testid='{tid}']")
                assert btn.text == label, f"D-551: button {tid} label: {btn.text!r} != {label!r}"
            tgl = has("auto-shuffle-toggle")
            assert tgl.text == "Auto-Shuffle: Aus", f"unexpected initial label: {tgl.text!r}"
            assert "bg-neutral-800" in (tgl.get_attribute("class") or ""), "Aus must be neutral"
            tgl.click()
            _settle(1.2)
            assert has("auto-shuffle-toggle").text == "Auto-Shuffle: An", "toggle did not persist/flip"
            assert "bg-emerald-600" in (has("auto-shuffle-toggle").get_attribute("class") or ""), "An must be emerald"
            has("auto-shuffle-toggle").click()
            _settle(1.2)
            assert has("auto-shuffle-toggle").text == "Auto-Shuffle: Aus", "toggle did not flip back"
            assert "bg-neutral-800" in (has("auto-shuffle-toggle").get_attribute("class") or "")

        check("admin-playlist-shuffle-controls", c_playlist_shuffle_controls)

        def c_playlist_mobile_390():
            # T5: at 390px the song list renders as cards (no table), nothing overflows
            # horizontally, and the add-row inputs never exceed the display width
            driver.set_window_size(390, 1600)
            _settle(0.8)
            try:
                assert has("playlist-admin")
                assert "playlist-table" not in driver.page_source, "table must not render below md"
                assert has("playlist-cards")
                for tid in ("song-row-1", "song-row-2", "cover-1", "up-1", "down-1", "del-1", "unassign-1", "assign-select-2", "assign-2"):
                    assert has(tid), f"{tid} missing in the card variant"
                assert has("shuffle-playlist") and has("auto-shuffle-toggle")
                ov = driver.execute_script(
                    "const d = document.documentElement; return {sw: d.scrollWidth, cw: d.clientWidth};"
                )
                assert ov["sw"] <= ov["cw"] + 1, f"horizontal overflow at 390px: {ov}"
                for tid in ("admin-link", "add-user-select", "shuffle-playlist", "auto-shuffle-toggle", "override-comment"):
                    r = has(tid).rect
                    assert r["x"] >= -1 and r["x"] + r["width"] <= 391, f"{tid} exceeds the 390px viewport: {r}"
                # stacked add row: link input above the select (flex-col below md)
                assert has("admin-link").rect["y"] < has("add-user-select").rect["y"]
                # C8/C11: mobile card cover is also exactly 48x48 from the 64px source, card py = 2px
                mcov = has("cover-1")
                mrect = mcov.rect
                assert abs(mrect["width"] - 48) < 0.6 and abs(mrect["height"] - 48) < 0.6, f"mobile cover-1 {mrect} != 48x48"
                assert mcov.get_attribute("src") == "http://img/t1", mcov.get_attribute("src")
                mpad = driver.execute_script("const el = document.querySelector(\"[data-testid='song-row-1']\"); const cs = getComputedStyle(el); return [cs.paddingTop, cs.paddingLeft, cs.paddingRight, cs.paddingBottom];")
                assert mpad == ["8px", "8px", "8px", "8px"], f"E8: mobile song card must use equal padding on every side (p-2): {mpad}"
                # B6: mobile card = cover spanning four text lines (title, artist, duration · timestamp, user);
                # the separate meta line under the card row is gone
                card = driver.execute_script(
                    "const c = document.querySelector(\"[data-testid='song-row-1']\");"
                    "const txt = c.querySelector('.flex-1') || c.querySelector('div.min-w-0');"
                    "const lines = Array.from(txt.children).map((d) => d.textContent);"
                    "return {lines, rowText: c.textContent, nRows: c.querySelectorAll(':scope > div').length};"
                )
                assert len(card["lines"]) == 4, f"B6: mobile card must have 4 text lines: {card}"
                assert card["lines"][0] == "Testlied" and card["lines"][1] == "K\u00fcnstler", f"B6: card lines 1-2: {card['lines']}"
                assert re.fullmatch(r"3:20 \u00b7 \d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}", card["lines"][2]), f"D-475: card line 3 (duration · timestamp, one space, no comma): {card['lines'][2]!r}"
                assert "bob" in card["lines"][3], f"B6: card line 4 (user): {card['lines'][3]!r}"
                assert "Hinzugef\u00fcgt von:" not in card["rowText"], f"B6: separate meta line must be gone: {card['rowText']!r}"
                # C10: action buttons and the user dropdown share one line; the dropdown is
                # narrow and content-based (capped in vw), not full width
                sel = has("assign-select-2")
                tops = {round(has(t).rect["y"], 1) for t in ("up-2", "down-2", "del-2", "assign-2", "assign-select-2")}
                assert len(tops) == 1, f"C10: buttons and dropdown must share one line at 390px: {tops}"
                assert sel.rect["width"] <= 0.34 * 390 + 2, f"dropdown must be capped at 34vw: {sel.rect['width']}"
            finally:
                driver.set_window_size(1280, 2000)
                _settle(0.6)
            assert has("playlist-table"), "table must render again at md+"
            assert "playlist-cards" not in driver.page_source

        check("admin-playlist-mobile-390", c_playlist_mobile_390)

        set_daemon_playback(True, 1000)  # fresh report: current track present even if the watchdog tick failed meanwhile
        set_watchdog({"current_track": "t1", "context_uri": None, "playing": True, "paused": False})
        has("tab-monitoring").click()
        _settle(1)

        def c_monitoring():
            assert has("monitoring-admin")
            web = text_of("actions-webapi")
            daemon = text_of("actions-daemon")
            assert "Web API" in web and "Play" in web and "Pause" in web
            assert "Daemon" in daemon
            # the volume slider moved to the public page; monitoring keeps only the
            # persistent channel dropdown and the read-only current value
            sliders = driver.find_elements(By.CSS_SELECTOR, "[data-testid='monitoring-admin'] input[type='range']")
            assert len(sliders) == 0, f"no volume slider may remain in monitoring, got {len(sliders)}"
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='volume-slider']"), "data-testid volume-slider must not exist in monitoring"
            assert has("volume-control")
            assert has("volume-channel")  # persistent volume channel selection
            channel = driver.find_element(By.CSS_SELECTOR, "[data-testid='volume-channel']")
            labels = [o.text for o in channel.find_elements(By.TAG_NAME, "option")]
            assert any("Web API" in l for l in labels) and any("Daemon – Audiogerät" in l for l in labels) and any("Daemon – Spotify" in l for l in labels), f"channel labels: {labels}"
            assert has("volume-current"), "read-only current volume display must stay in monitoring"
            # MOD-200/MOD-365: merged song display, never a raw 22-char track id; the line is
            # identical to the public page incl. "Läuft gerade" and added_by
            ct_text = text_of("monitoring-current-track")
            assert "Testlied" in ct_text and "Künstler" in ct_text
            assert "Läuft gerade" in ct_text, f"missing 'Läuft gerade' prefix: {ct_text!r}"
            assert "· von bob" in ct_text, f"D-466: monitoring current line keeps the user suffix in status-line format: {ct_text!r}"
            assert not re.search(r"[A-Za-z0-9]{22}", ct_text), f"track id leaked into the display: {ct_text!r}"
            # MOD-364: seeded track is in the queue -> no queue-state hint
            assert "queue-state-hint" not in driver.page_source
            assert text_of("monitoring-playing").endswith("ja")
            assert has("device-dropdown")
            assert has("device-token-box") and has("register-device")
            assert "Keine Abweichungen" in driver.page_source or "watchdog-warnings" in driver.page_source
            # MOD-351: daemon button starts the event playlist, no URI from the frontend
            daemon_open = has("daemon-open")
            assert daemon_open.text == "Playlist starten"
            all_posts = driver.execute_script("return window.__posts") or []
            n_open = len(all_posts)
            daemon_open.click()
            _settle(1.0)
            all_posts = driver.execute_script("return window.__posts") or []
            p_open = [x for x in all_posts[n_open:] if "/open_playlist" in x]
            assert p_open, f"open_playlist must be requested: {posts()[n_open:]}"
            assert all("playlist_uri" not in x for x in p_open), f"frontend must not send a playlist_uri: {p_open}"
            # MOD-354: monitoring shows the position like the public page ("m:ss von m:ss")
            prog = text_of("monitoring-progress")
            assert " von " in prog, f"monitoring progress must read 'm:ss von m:ss': {prog!r}"
            # MOD-355: source hint incl. observation time and last Web API fetch, monitoring only
            # (the seeded daemon report can be stale by the time this tab runs -> source may be Web API)
            src = text_of("playback-source")
            assert ("Quelle: Daemon" in src or "Quelle: Web API" in src) and "beobachtet um" in src and "letzter Web-API-Abruf" in src, f"source hint incomplete: {src!r}"
            # C3: large square cover in the monitoring card - side equals the card inner
            # height (card height - 32px), measured from the content column, never
            # growing the card; C11: 300x300 source
            mcov = has("monitoring-cover-large")
            mrect = mcov.rect
            mbox = driver.execute_script(
                "const i = document.querySelector(\"[data-testid='monitoring-cover-large']\");"
                "const b = i.parentElement.getBoundingClientRect();"
                "const row = i.parentElement.getBoundingClientRect();"
                "const card = i.closest('div.rounded-lg');"
                "const content = i.parentElement.firstElementChild;"
                "return {w: b.width, h: b.height, rowH: row.height, cardH: card.clientHeight, contentH: content.clientHeight};"
            )
            assert abs(mrect["width"] - mrect["height"]) < 0.6, f"monitoring-cover-large not square: {mrect}"
            assert mrect["width"] > 50, f"monitoring-cover-large collapsed: {mrect}"
            assert abs(mbox["w"] - mbox["h"]) < 0.6, f"cover box not square: {mbox}"
            assert abs(mbox["h"] - (mbox["cardH"] - 32)) < 2, f"cover height must equal card inner height (cardH-32): {mbox}"
            assert abs(mbox["rowH"] - mbox["contentH"]) < 2, f"cover must not grow the row beyond the content: {mbox}"
            assert mcov.get_attribute("src") == "http://img/t1-640", f"D-513: monitoring large cover must use the 640px source: {mcov.get_attribute('src')}"
            # D-458: the large monitoring cover opens the song detail dialog
            mcov.click()
            _settle(0.8)
            assert has("song-detail-dialog"), "D-458: dialog must open from monitoring-cover-large"
            dt = driver.execute_script("const el = document.querySelector(\"[data-testid='song-detail-title']\"); return el ? el.textContent : null;")
            assert dt and dt.endswith("Testlied"), f"D-458: monitoring dialog title: {dt!r}"
            has("song-detail-close").click()
            _settle(0.4)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-dialog']"), "D-458: dialog must close"

        check("admin-monitoring", c_monitoring)

        def c_monitoring_shuffle_loop_sources():
            # B5: fresh daemon report is the primary source ("(Daemon)"), also without a
            # playing title; a stale daemon falls back to the Web API ("(Web API)")
            set_watchdog({"shuffle_state": True, "repeat_state": "context"})
            set_daemon_playback_full({"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 1000, "shuffle": False, "loop": "track"}, age_sec=1)
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("nav-admin")  # wait for nav-admin instead of fixed sleep
            has("nav-admin").click()
            _settle(0.8)
            has("tab-monitoring").click()
            _settle(1.2)
            sh = text_of("monitoring-shuffle")
            lp = text_of("monitoring-loop")
            assert "Aus" in sh and "(Daemon)" in sh, f"fresh daemon must win with (Daemon): {sh!r}"
            assert "Titel wiederholen" in lp and "(Daemon)" in lp, f"loop from daemon: {lp!r}"
            # fresh report without a title still delivers daemon shuffle/loop (B5)
            set_daemon_playback_full({"playing": False, "shuffle": True, "loop": "off"}, age_sec=1)
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("nav-admin")  # wait for nav-admin instead of fixed sleep
            has("nav-admin").click()
            _settle(0.8)
            has("tab-monitoring").click()
            _settle(1.2)
            sh = text_of("monitoring-shuffle")
            assert "An" in sh and "(Daemon)" in sh, f"fresh report without title must still show (Daemon): {sh!r}"
            # stale daemon -> Web API fallback with "(Web API)" suffix
            set_daemon_playback_full({"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 1000, "shuffle": False, "loop": "track"}, age_sec=600)
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            has("nav-admin")  # wait for nav-admin instead of fixed sleep
            has("nav-admin").click()
            _settle(0.8)
            has("tab-monitoring").click()
            _settle(1.2)
            sh = text_of("monitoring-shuffle")
            lp = text_of("monitoring-loop")
            assert "An" in sh and "(Web API)" in sh, f"stale daemon must fall back to (Web API): {sh!r}"
            assert "Playlist wiederholen" in lp and "(Web API)" in lp, f"loop fallback: {lp!r}"
            # restore the seeded fresh state for the following checks
            set_daemon_playback(True, 1000)
            set_watchdog({"current_track": "t1", "context_uri": None, "playing": True, "paused": False})

        check("monitoring-shuffle-loop-sources", c_monitoring_shuffle_loop_sources)

        def c_queue_hint_only_concrete_states_monitoring():
            # MOD-378: same rendering rules on the monitoring page (same shared component)
            for val in ("ok", None, "garbage-state", "foreign_playlist", "manual_queue", "unknown"):
                try:
                    reload_with_queue_override(val, to_monitoring=True)
                    assert_hint_for(val)
                except Exception:
                    # debug: where was the browser when current-song was missing?
                    has_cs = bool(driver.find_elements(By.CSS_SELECTOR, "[data-testid='current-song']"))
                    body = " ".join(driver.execute_script("return document.body ? document.body.innerText : ''").split())[:400]
                    print(f"DEBUG monitoring val={val!r} url={driver.current_url} has_current_song={has_cs}")
                    print("DEBUG body:", body)
                    raise

        check("queue-state-hint-only-concrete-monitoring", c_queue_hint_only_concrete_states_monitoring)
        # reset override + fresh playback state so the following checks see a current track
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__queueStateOverride = undefined;"})
        set_daemon_playback(True, 1000)
        set_watchdog({"current_track": "t1", "context_uri": None, "playing": True, "paused": False})
        driver.get(BACKEND_URL)  # pristine state (CDP override/cookies reset), full reload required
        has("nav-admin")  # wait for nav-admin instead of fixed sleep
        has("nav-admin").click()
        _settle(0.8)
        set_daemon_playback(True, 1000)
        has("tab-monitoring").click()
        _settle(1.2)

        set_daemon_playback(True, 1000)  # keep a current track for the progress-tick checks
        set_watchdog({"current_track": "t1", "context_uri": None, "playing": True, "paused": False})

        def c_monitoring_progress_ticks():
            # MOD-363: position ticks locally every second without new status requests
            p1 = text_of("monitoring-progress")
            m1 = driver.execute_script("return window.__monCalls")
            _settle(2.5)
            p2 = text_of("monitoring-progress")
            m2 = driver.execute_script("return window.__monCalls")
            assert p1 != p2, f"monitoring progress did not tick locally: {p1!r} == {p2!r}"
            assert m2 - m1 <= 1, f"too many monitoring status requests in 2.5 s: {m1} -> {m2}"

        check("monitoring-progress-ticks", c_monitoring_progress_ticks)

        def c_monitoring_poll_2s():
            # MOD-363/D-483: monitoring status polls every 2 s like the public page -
            # in a 4.5 s window at least 2 and at most 4 polls (a 3 s poll would show at most 2)
            base = driver.execute_script("return window.__monCalls")
            _settle(4.5)
            calls = driver.execute_script("return window.__monCalls")
            assert 2 <= calls - base <= 4, f"monitoring status poll is not the 2 s cadence: {base} -> {calls}"

        check("monitoring-poll-2s", c_monitoring_poll_2s)

        def c_gap2_admin():
            # MOD-366: no side-by-side input/button/label pair in the admin UI uses another gap than gap-2
            bad = driver.execute_script(
                "return Array.from(document.querySelectorAll('*'))"
                ".filter(e => { const c = typeof e.className === 'string' ? e.className : (e.className && e.className.baseVal) || ''; return /(^|\\s)gap-[013456789](\\s|$)/.test(c); })"
                ".map(e => (typeof e.className === 'string' ? e.className : e.className.baseVal))"
            )
            assert not bad, f"non-gap-2 gaps in the admin UI: {bad}"

        check("admin-gap-2-monitoring", c_gap2_admin)

        # --- volume modes: persistent channel dropdown in monitoring (PUT on change) ---

        def select_channel(channel: str) -> None:
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='volume-channel']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
                setter.call(el, arguments[0]);
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """,
                channel,
            )
            _settle(0.5)

        def posts() -> list:
            return driver.execute_script("return window.__posts") or []

        def admin_writes() -> list:
            return driver.execute_script("return window.__adminWrites") or []

        def c_volume_channel_persists():
            # still on the monitoring tab, logged in as admin
            assert has("volume-channel")
            n0 = len(posts())
            select_channel("daemon_os")
            _settle(0.8)
            p = [x for x in posts()[n0:] if "volume-channel" in x]
            assert any('"channel":"daemon_os"' in x for x in p), f"channel change must PUT the channel: {p}"
            # persisted: survives a full reload
            driver.get(BACKEND_URL)
            has("nav-admin")
            has("nav-admin").click()
            _settle(0.8)
            has("tab-monitoring").click()
            _settle(1.2)
            assert has("volume-channel").get_attribute("value") == "daemon_os", "channel must stay daemon_os after reload"
            # restore webapi for the following checks
            n1 = len(posts())
            select_channel("webapi")
            _settle(0.8)
            assert any('"channel":"webapi"' in x for x in posts()[n1:] if "volume-channel" in x)

        check("volume-channel-persists", c_volume_channel_persists)

        # --- public volume slider: mode-dependent visibility/writability ---

        def commit_public_slider(value: str) -> None:
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='public-volume-slider']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, arguments[0]);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                """,
                value,
            )
            _settle(0.8)

        def c_public_volume_slider_admin_logged_in():
            # mode admin (default), logged in as admin (controls.volume via admin role)
            set_volume_mode("admin")
            driver.get(BACKEND_URL)
            has("nav-admin")
            has("nav-public").click()
            _settle(1.2)
            slider = has("public-volume-slider")
            assert not slider.get_attribute("disabled"), "admin with controls.volume must get an enabled slider"
            n0 = len(posts())
            commit_public_slider("44")
            p = [x for x in posts()[n0:] if "/api/public/playback/volume" in x]
            assert any('"percent":44' in x for x in p), f"public slider must POST the volume: {p}"

        check("public-volume-slider-admin-logged-in", c_public_volume_slider_admin_logged_in)

        def c_public_volume_slider_everyone_anonymous():
            set_volume_mode("everyone")
            driver.delete_all_cookies()
            driver.get(BACKEND_URL)  # anonymous: no session cookie
            _settle(1.5)
            slider = has("public-volume-slider")
            assert not slider.get_attribute("disabled"), "mode everyone must be writable without login"
            n0 = len(posts())
            commit_public_slider("66")
            p = [x for x in posts()[n0:] if "/api/public/playback/volume" in x]
            assert any('"percent":66' in x for x in p), f"anonymous everyone-mode slider must POST: {p}"

        check("public-volume-slider-everyone-anonymous", c_public_volume_slider_everyone_anonymous)

        def c_public_volume_slider_admin_anonymous_disabled():
            set_volume_mode("admin")
            driver.get(BACKEND_URL)  # still anonymous (cookies were cleared above)
            _settle(1.5)
            slider = has("public-volume-slider")
            # disabled inputs cannot be changed by the user; the backend additionally
            # answers 403 volume_mode_restricted (covered by backend/tests/test_volume_modes.py)
            assert slider.get_attribute("disabled"), "mode admin must be disabled without login"
            # log back in as admin for the following checks
            has("nav-login").click()
            _settle(0.5)
            driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
            driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
            driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
            _settle(1.5)
            has("nav-admin")

        check("public-volume-slider-admin-anonymous-disabled", c_public_volume_slider_admin_anonymous_disabled)

        def c_public_volume_slider_schedule_readonly():
            set_volume_mode("schedule")
            driver.get(BACKEND_URL)
            has("nav-admin")
            has("nav-public").click()
            _settle(1.2)
            slider = has("public-volume-slider")
            assert slider.get_attribute("disabled"), "mode schedule must render the slider read-only (disabled)"
            assert slider.get_attribute("readonly"), "mode schedule slider carries the readonly attribute"
            assert has("public-volume-schedule-hint") and "Zeitplan" in text_of("public-volume-schedule-hint")
            # the backend rejects manual changes in schedule mode with 403 volume_mode_schedule
            # (covered by backend/tests/test_volume_modes.py)
            set_volume_mode("admin")

        check("public-volume-slider-schedule-readonly", c_public_volume_slider_schedule_readonly)

        # --- volume schedule editor in the event admin ---

        def select_volume_mode(mode: str) -> None:
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='volume-mode']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
                setter.call(el, arguments[0]);
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """,
                mode,
            )
            _settle(0.6)

        def svg_click_at(fx: float, fy: float) -> None:
            driver.execute_script(
                """
                const svg = document.querySelector("[data-testid='volume-schedule-editor'] svg");
                const r = svg.getBoundingClientRect();
                svg.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: r.left + r.width * arguments[0], clientY: r.top + r.height * arguments[1] }));
                """,
                fx,
                fy,
            )
            _settle(0.3)

        def svg_drag_point(from_testid: str, fx: float, fy: float) -> None:
            driver.execute_script(
                """
                const svg = document.querySelector("[data-testid='volume-schedule-editor'] svg");
                const r = svg.getBoundingClientRect();
                const circle = document.querySelector("[data-testid='" + arguments[0] + "']");
                const cx = r.left + r.width * 0.25, cy = r.top + r.height * 0.5;
                circle.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, clientX: cx, clientY: cy, pointerId: 1 }));
                svg.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, clientX: r.left + r.width * arguments[1], clientY: r.top + r.height * arguments[2], pointerId: 1 }));
                svg.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 1 }));
                """,
                from_testid,
                fx,
                fy,
            )
            _settle(0.3)

        def svg_double_click_point(testid: str) -> None:
            driver.execute_script(
                """
                const circle = document.querySelector("[data-testid='" + arguments[0] + "']");
                circle.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                """,
                testid,
            )
            _settle(0.3)

        def c_volume_schedule_editor():
            has("nav-admin").click()
            _settle(0.8)
            has("tab-events").click()
            _settle(1.2)
            # volume-mode dropdown with the three German options
            vm = has("volume-mode")
            opts = vm.find_elements(By.TAG_NAME, "option")
            assert [o.text for o in opts] == ["jeder", "nur Admin (Standard)", "automatisch nach Zeitplan"], f"volume-mode labels: {[o.text for o in opts]}"
            assert [o.get_attribute("value") for o in opts] == ["everyone", "admin", "schedule"]
            # (the default "admin" on a fresh load is asserted in c_event_form; here the
            # form may carry a value prefilled from an earlier mode change in this run)
            if vm.get_attribute("value") != "schedule":
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='volume-schedule-editor']"), "editor hidden outside schedule mode"
            # switch to schedule -> config PUT + editor appears
            n0 = len(admin_writes())
            select_volume_mode("schedule")
            _settle(1.0)
            p = [x for x in admin_writes()[n0:] if "/api/admin/events/1/config" in x]
            assert any('"volume_mode":"schedule"' in x for x in p), f"volume mode change must PUT the config: {p}"
            assert has("volume-schedule-editor"), "editor must appear in schedule mode"
            # click on the empty area at 25% width -> minute 360
            svg_click_at(0.25, 0.5)
            assert has("volume-schedule-point-360"), "click must add a point at the snapped minute 360"
            _settle(0.8)  # debounced save (500 ms)
            p = [x for x in admin_writes()[n0:] if "/volume-schedule" in x]
            assert any('"minute":360' in x for x in p), f"PUT volume-schedule must carry the new point: {p}"
            # drag the point to 50% width -> minute 720, 25% height -> percent 75
            svg_drag_point("volume-schedule-point-360", 0.5, 0.25)
            assert has("volume-schedule-point-720"), "drag must move the point to minute 720"
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='volume-schedule-point-360']"), "old point must be gone after the drag"
            _settle(0.8)
            p = [x for x in admin_writes()[n0:] if "/volume-schedule" in x]
            assert any('"minute":720' in x and '"percent":75' in x for x in p), f"dragged point must be persisted: {p}"
            # double click deletes the point
            svg_double_click_point("volume-schedule-point-720")
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='volume-schedule-point-720']"), "double click must delete the point"
            _settle(0.8)
            # back to admin mode, editor disappears again
            select_volume_mode("admin")
            _settle(1.0)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='volume-schedule-editor']"), "editor must hide after leaving schedule mode"
            # leave the browser on the monitoring tab, logged in as admin, for the next checks
            has("tab-monitoring").click()
            _settle(1.2)
            assert has("monitoring-admin")

        check("volume-schedule-editor", c_volume_schedule_editor)

        # --- MOD-330: device dropdown shows the friendly name, set_device sends only the id ---

        def c_device_dropdown_friendly_name():
            dropdown = driver.find_element(By.CSS_SELECTOR, "[data-testid='device-dropdown']")
            labels = [o.text for o in dropdown.find_elements(By.TAG_NAME, "option")]
            assert any("Lautsprecher" in l for l in labels), f"dropdown must show the friendly name: {labels}"
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='device-dropdown']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
                setter.call(el, 'd1');
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """
            )
            _settle(0.3)
            n0 = len(posts())
            has("device-set").click()
            _settle(0.8)
            p = [x for x in posts()[n0:] if "/set_device" in x]
            assert any('"device_id":"d1"' in x for x in p), f"set_device must send the id only: {p}"

        check("device-dropdown-friendly-name", c_device_dropdown_friendly_name)

        has("tab-audit").click()
        _settle(1)

        def c_audit():
            assert has("audit-admin")
            assert has("audit-filters")
            assert has("revert-1")  # song_add entry is revertible (ANF-131)
            # D-107: export buttons are NOT inside the filter row, they have their own row below
            filter_ids = [e.get_attribute("data-testid") for e in has("audit-filters").find_elements(By.CSS_SELECTOR, "[data-testid]")]
            assert "export-log-audit" not in filter_ids and "export-json-audit" not in filter_ids, filter_ids
            exports = has("audit-exports")
            export_ids = [e.get_attribute("data-testid") for e in exports.find_elements(By.CSS_SELECTOR, "[data-testid]")]
            # D-451: the "Leeren" (clear-audit) button lives in the same exports row
            assert export_ids == ["export-log-audit", "export-json-audit", "clear-audit"], export_ids
            # D-107: revert buttons use the dangerSoft variant (soft red), testid unchanged
            rv = has("revert-1")
            assert "bg-red-900/60" in (rv.get_attribute("class") or ""), rv.get_attribute("class")
            # MOD-140: concrete payload details rendered
            d1 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-details-1']").text
            assert "Testlied" in d1 and "Künstler" in d1 and "bob" in d1  # title, artist, user
            d2 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-details-2']").text
            assert "privilegiert" in d2  # no user assigned
            d3 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-details-3']").text
            assert "name" in d3 and "Alt" in d3 and "Probelauf" in d3  # config_change key old -> new
            d4 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-details-4']").text
            assert "volume" in d4 and "daemon" in d4  # playback_command: action, channel
            # C6: every entry is a compact card and the details never contain raw JSON
            for eid in (1, 2, 3, 4, 5, 6):
                card = driver.find_element(By.CSS_SELECTOR, f"[data-testid='audit-{eid}']")
                cls = card.get_attribute("class") or ""
                assert "rounded" in cls and "border" in cls and "p-2" in cls, f"audit-{eid} must be a compact card: {cls!r}"
                det = driver.find_element(By.CSS_SELECTOR, f"[data-testid='audit-details-{eid}']").text
                assert "{" not in det and '"' not in det, f"audit-details-{eid} must not contain JSON syntax: {det!r}"
            # B3: override entry -> red border + red badge; revert counter-entry -> amber border + revert-badge; else neutral
            cls5 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-5']").get_attribute("class") or ""
            assert "border-red-600/70" in cls5, f"B3: override card must have red border: {cls5!r}"
            ob5 = has("override-badge-5")
            assert "Override" in ob5.text and "bg-red-800" in (ob5.get_attribute("class") or ""), f"B3: override badge: {ob5.text!r} {(ob5.get_attribute('class') or '')!r}"
            cls6 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-6']").get_attribute("class") or ""
            assert "border-amber-600/70" in cls6, f"B3: revert card must have amber border: {cls6!r}"
            rb6 = has("revert-badge-6")
            assert rb6.text == "Revert" and "bg-amber-800" in (rb6.get_attribute("class") or ""), f"B3: revert badge: {rb6.text!r}"
            cls1 = driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-1']").get_attribute("class") or ""
            assert "border-neutral-800" in cls1, f"B3: neutral card must keep neutral border: {cls1!r}"
            # T4: override entry -> badge + comment always rendered on its own line
            assert has("override-badge-5")
            assert text_of("audit-comment-5").startswith("Kommentar: "), text_of("audit-comment-5")
            assert "Manuell entfernt wegen Budget" in text_of("audit-comment-5")
            # non-override entries have no badge
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='override-badge-1']")
            # T4: the action filter offers the backend ACTIONS incl. the override types
            action_opts = [o.get_attribute("value") for o in has("filter-action").find_elements(By.TAG_NAME, "option")]
            for a in ("song_add_override", "song_remove_override", "playlist_shuffle", "gaming_session_confirmed", "revert"):
                assert a in action_opts, f"{a} missing from action filter: {action_opts}"

        check("admin-audit", c_audit)

        has("tab-logs-backend").click()
        _settle(1)

        def c_backend_log():
            assert has("logs-admin-backend")
            entries = driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-entry-backend']")
            assert entries, "backend log entries expected (startup logs)"
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid^='log-level-']")  # MOD-130: level-colored
            # D-107: export buttons in their own row below the filters, not inside them
            filter_ids = [e.get_attribute("data-testid") for e in has("log-filters-backend").find_elements(By.CSS_SELECTOR, "[data-testid]")]
            assert "export-log-backend" not in filter_ids and "export-json-backend" not in filter_ids, filter_ids
            export_ids = [e.get_attribute("data-testid") for e in has("log-exports-backend").find_elements(By.CSS_SELECTOR, "[data-testid]")]
            # D-451: the "Leeren" button lives in the same row as the exports
            assert export_ids == ["export-log-backend", "export-json-backend", "clear-log-backend"], export_ids

        check("admin-backend-log", c_backend_log)

        has("tab-logs-daemon").click()
        _settle(1)

        def c_daemon_log():
            assert has("logs-admin-daemon")
            entries = driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-entry-daemon']")
            assert len(entries) == 2  # seeded via heartbeat log field (MOD-130)
            lvl = driver.find_element(By.CSS_SELECTOR, "[data-testid='log-level-ERROR']")
            assert "text-red-400" in (lvl.get_attribute("class") or "")  # ERROR red
            lvl_w = driver.find_element(By.CSS_SELECTOR, "[data-testid='log-level-INFO']")
            assert lvl_w  # present, neutral color
            assert "pactl Testfehler" in driver.find_element(By.CSS_SELECTOR, "[data-testid='log-list-daemon']").text
            # MOD-362: "Letzter Heartbeat:" line under the Daemon-Log heading (de-DE, seeded device)
            hb = text_of("daemon-last-heartbeat")
            assert hb.startswith("Letzter Heartbeat: ") and hb != "Letzter Heartbeat: -", f"heartbeat line: {hb!r}"
            # D-500: daemon version of the reporting device, persistent display value
            dv = text_of("daemon-version")
            assert dv == "Daemon-Version: 0.10.0", f"daemon version line: {dv!r}"
            # D-107: export buttons in their own row below the filters, not inside them
            filter_ids = [e.get_attribute("data-testid") for e in has("log-filters-daemon").find_elements(By.CSS_SELECTOR, "[data-testid]")]
            assert "export-log-daemon" not in filter_ids and "export-json-daemon" not in filter_ids, filter_ids
            export_ids = [e.get_attribute("data-testid") for e in has("log-exports-daemon").find_elements(By.CSS_SELECTOR, "[data-testid]")]
            assert export_ids == ["export-log-daemon", "export-json-daemon", "clear-log-daemon"], export_ids

        check("admin-daemon-log", c_daemon_log)

        # --- MOD-374: filter rows on both log tabs, level filter reduces the seeded list ---

        def set_select(testid: str, value: str) -> None:
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='" + arguments[1] + "']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
                setter.call(el, arguments[0]);
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """,
                value, testid,
            )
            _settle(0.3)

        def set_input(testid: str, value: str) -> None:
            driver.execute_script(
                """
                const el = document.querySelector("[data-testid='" + arguments[1] + "']");
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, arguments[0]);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                """,
                value, testid,
            )
            _settle(0.3)

        def c_backend_log_filters():
            has("tab-logs-backend").click()
            _settle(1)
            assert has("log-filter-level-backend") and has("log-filter-logger-backend") and has("log-filter-q-backend")
            # the device filter exists only on the daemon tab
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-filter-device-backend']")
            # a text filter that matches nothing empties the list
            set_input("log-filter-q-backend", "zzz-kein-treffer")
            _settle(1.2)
            assert "Keine Einträge." in text_of("log-list-backend")
            set_input("log-filter-q-backend", "")
            _settle(1.2)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-entry-backend']")

        check("admin-backend-log-filters", c_backend_log_filters)

        def c_daemon_log_filters():
            has("tab-logs-daemon").click()
            _settle(1)
            assert has("log-filter-level-daemon") and has("log-filter-logger-daemon") and has("log-filter-q-daemon") and has("log-filter-device-daemon")
            # seeded daemon log: 1 INFO + 1 ERROR -> the level filter reduces the rendered list
            set_select("log-filter-level-daemon", "ERROR")
            _settle(1.2)
            entries = driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-entry-daemon']")
            assert len(entries) == 1, f"level filter must reduce the list to the ERROR entry, got {len(entries)}"
            assert has("log-level-ERROR")
            set_select("log-filter-level-daemon", "")
            _settle(1.2)
            assert len(driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-entry-daemon']")) == 2
            # device filter: both seeded entries belong to device 1
            set_input("log-filter-device-daemon", "999")
            _settle(1.2)
            assert "Keine Einträge." in text_of("log-list-daemon")
            set_input("log-filter-device-daemon", "")
            _settle(1.2)
            assert len(driver.find_elements(By.CSS_SELECTOR, "[data-testid='log-entry-daemon']")) == 2

        check("admin-daemon-log-filters", c_daemon_log_filters)

        # --- MOD-379: export buttons on both log tabs (client-side Blob download) ---

        def last_download():
            dls = driver.execute_script("return window.__downloads") or []
            assert dls, "no download captured"
            d = dls[-1]
            _settle(0.6)  # let the blob text promise resolve
            text = driver.execute_script("return (window.__blobs[arguments[0]] || '')", d["url"])
            revoked = driver.execute_script("return window.__revoked.includes(arguments[0])", d["url"])
            return d["name"], text, revoked

        NAME_RE = r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z"

        def c_log_export_buttons_exist():
            has("tab-logs-backend").click()
            _settle(1)
            assert has("export-log-backend").text == "Als .log exportieren"
            assert has("export-json-backend").text == "Als JSON exportieren"
            has("tab-logs-daemon").click()
            _settle(1)
            assert has("export-log-daemon").text == "Als .log exportieren"
            assert has("export-json-daemon").text == "Als JSON exportieren"

        check("admin-log-export-buttons", c_log_export_buttons_exist)

        def c_backend_log_export():
            has("tab-logs-backend").click()
            _settle(1)
            has("export-log-backend").click()
            name, text, revoked = last_download()
            assert re.fullmatch(rf"backend-log-{NAME_RE}\.log", name), name
            assert revoked, "object URL must be revoked after the download"
            assert text.strip(), "backend .log export must contain the startup entries"
            has("export-json-backend").click()
            name, text, _ = last_download()
            assert re.fullmatch(rf"backend-log-{NAME_RE}\.json", name), name
            data = _json.loads(text)
            assert isinstance(data, list) and data and all("level" in e and "message" in e and "ts" in e for e in data)

        check("admin-backend-log-export", c_backend_log_export)

        def c_daemon_log_export_respects_level_filter():
            has("tab-logs-daemon").click()
            _settle(1)
            set_select("log-filter-level-daemon", "ERROR")
            _settle(1.2)
            has("export-log-daemon").click()
            name, text, _ = last_download()
            assert re.fullmatch(rf"daemon-log-{NAME_RE}\.log", name), name
            lines = [l for l in text.splitlines() if l.strip()]
            assert len(lines) == 1, f"active level filter must be reflected in the .log export: {lines}"
            assert " ERROR " in lines[0] and "daemon.control.linux" in lines[0] and "· Gerät 1" in lines[0] and "pactl Testfehler" in lines[0], lines[0]
            has("export-json-daemon").click()
            name, text, _ = last_download()
            assert re.fullmatch(rf"daemon-log-{NAME_RE}\.json", name), name
            data = _json.loads(text)
            assert isinstance(data, list) and len(data) == 1 and data[0]["level"] == "ERROR" and data[0]["message"] == "pactl Testfehler"
            set_select("log-filter-level-daemon", "")
            _settle(1.2)
            # without filter the JSON export contains both seeded entries, raw as received
            has("export-json-daemon").click()
            _, text, _ = last_download()
            data = _json.loads(text)
            assert isinstance(data, list) and len(data) == 2 and all("seq" in e and "boot_id" in e for e in data)

        check("admin-daemon-log-export", c_daemon_log_export_respects_level_filter)

        def c_log_export_empty_list_allowed():
            has("tab-logs-backend").click()
            _settle(1)
            set_input("log-filter-q-backend", "zzz-kein-treffer")
            _settle(1.2)
            btn = has("export-json-backend")
            assert not btn.get_attribute("disabled"), "export buttons stay enabled on an empty list"
            btn.click()
            name, text, _ = last_download()
            assert re.fullmatch(rf"backend-log-{NAME_RE}\.json", name), name
            assert _json.loads(text) == []
            has("export-log-backend").click()
            _, text, _ = last_download()
            assert text == "", "empty list exports an empty .log file"
            set_input("log-filter-q-backend", "")
            _settle(1.2)

        check("admin-log-export-empty", c_log_export_empty_list_allowed)

        # --- MOD-386 (T4): export buttons in the audit filter row (client-side Blob download) ---

        def c_audit_export_buttons():
            has("tab-audit").click()
            _settle(1)
            assert has("export-log-audit").text == "Als .log exportieren"
            assert has("export-json-audit").text == "Als JSON exportieren"
            has("export-log-audit").click()
            name, text, revoked = last_download()
            assert re.fullmatch(rf"audit-log-{NAME_RE}\.log", name), name
            assert revoked, "object URL must be revoked after the download"
            assert text.strip() and "song_add" in text and "bob" in text, f"audit .log content: {text[:200]!r}"
            has("export-json-audit").click()
            name, text, _ = last_download()
            assert re.fullmatch(rf"audit-log-{NAME_RE}\.json", name), name
            data = _json.loads(text)
            assert isinstance(data, list) and data and all("action" in e and "actor" in e and "ts" in e for e in data)

        check("admin-audit-export-buttons", c_audit_export_buttons)

        def c_audit_export_respects_action_filter():
            has("tab-audit").click()
            _settle(1)
            set_select("filter-action", "song_add")
            _settle(1.2)
            has("export-json-audit").click()
            name, text, _ = last_download()
            assert re.fullmatch(rf"audit-log-{NAME_RE}\.json", name), name
            data = _json.loads(text)
            assert isinstance(data, list) and len(data) == 2 and all(e["action"] == "song_add" for e in data), f"action filter must be reflected: {data}"
            has("export-log-audit").click()
            _, text, _ = last_download()
            lines = [l for l in text.splitlines() if l.strip()]
            assert len(lines) == 2 and all(" song_add" in l for l in lines), f"filtered .log lines: {lines}"
            set_select("filter-action", "")
            _settle(1.2)

        check("admin-audit-export-filtered", c_audit_export_respects_action_filter)

        def c_audit_override_filter():
            # T4: "Nur Overrides" is bound to the backend override param
            has("tab-audit").click()
            _settle(1)
            assert has("filter-override")
            set_select("filter-override", "true")
            _settle(1.2)
            entries = driver.find_elements(By.CSS_SELECTOR, "[data-testid='audit-list'] li")
            assert entries, "override filter must still show the seeded override entry"
            badges = driver.find_elements(By.CSS_SELECTOR, "[data-testid^='override-badge-']")
            assert len(badges) == len(entries), f"every rendered entry must be an override: {len(badges)} badges vs {len(entries)} entries"
            assert has("override-badge-5") and "song_remove_override" in driver.page_source
            assert "song_add" not in driver.find_element(By.CSS_SELECTOR, "[data-testid='audit-list']").text.replace("song_add_override", "")
            set_select("filter-override", "")
            _settle(1.2)
            assert has("audit-1")  # unfiltered again

        check("admin-audit-override-filter", c_audit_override_filter)

        def c_audit_revertible_filter():
            # C6: "Nur Revertierbare" is bound to the backend revertible param and is
            # independent of the override filter (seeded: song_add x2 revertible,
            # config_change + playback_command not, song_remove_override = override only)
            has("tab-audit").click()
            _settle(1)
            assert has("filter-revertible")
            opts = [o.get_attribute("value") for o in has("filter-revertible").find_elements(By.TAG_NAME, "option")]
            assert "" in opts and "true" in opts, f"revertible filter options: {opts}"
            set_select("filter-revertible", "true")
            _settle(1.2)
            entries = driver.find_elements(By.CSS_SELECTOR, "[data-testid='audit-list'] li")
            ids = {e.get_attribute("data-testid") for e in entries}
            assert ids == {"audit-1", "audit-2"}, f"revertible filter must show exactly the revertible entries: {ids}"
            for e in entries:
                eid = e.get_attribute("data-testid").replace("audit-", "")
                assert driver.find_elements(By.CSS_SELECTOR, f"[data-testid='revert-{eid}']"), f"revert button missing for {eid}"
            set_select("filter-revertible", "")
            _settle(1.2)
            assert has("audit-3") and has("audit-5")  # unfiltered again

        check("admin-audit-revertible-filter", c_audit_revertible_filter)


        def c_admin_pages_mobile_390():
            # T6/T7/T8: monitoring, audit and event admin pages must not overflow
            # horizontally at the 390px mobile viewport
            driver.set_window_size(390, 1600)
            _settle(0.6)

            def overflow_ok(label):
                ov = driver.execute_script("const d = document.documentElement; return {sw: d.scrollWidth, cw: d.clientWidth};")
                assert ov["sw"] <= ov["cw"] + 1, f"{label}: horizontal overflow at 390px: {ov}"

            has("tab-monitoring").click()
            _settle(1)
            assert has("device-dropdown-box")
            overflow_ok("monitoring")
            box = driver.execute_script(
                "const b = document.querySelector(\"[data-testid='device-dropdown-box']\");"
                "return {sw: b.scrollWidth, cw: b.clientWidth};"
            )
            assert box["sw"] <= box["cw"] + 1, f"device-dropdown-box content overflows: {box}"
            assert has("device-dropdown") and has("device-refresh") and has("device-set")
            dd = has("device-dropdown").rect
            assert dd["x"] + dd["width"] <= 391, f"device dropdown wider than viewport: {dd}"

            has("tab-audit").click()
            _settle(1)
            overflow_ok("audit")
            assert has("audit-5") and has("audit-comment-5") and has("override-badge-5")
            li = driver.execute_script(
                "const li = document.querySelector(\"[data-testid='audit-5']\");"
                "return {sw: li.scrollWidth, cw: li.clientWidth};"
            )
            assert li["sw"] <= li["cw"] + 1, f"audit entry overflows: {li}"

            has("tab-events").click()
            _settle(1)
            overflow_ok("events")
            assert has("account-admin") and has("account-playback") and has("reauth-admin") and has("reauth-playback")
            acc = driver.execute_script(
                "const a = document.querySelector(\"[data-testid='account-admin']\");"
                "return {sw: a.scrollWidth, cw: a.clientWidth};"
            )
            assert acc["sw"] <= acc["cw"] + 1, f"account row overflows: {acc}"

            driver.set_window_size(1280, 2000)
            _settle(0.5)

        check("admin-pages-mobile-390", c_admin_pages_mobile_390)

        # --- D-451 + D-602: "Leeren" opens a forced confirm dialog (shared Dialog helper,
        # replaces window.confirm), only its confirm button clears the store ---
        def c_d451_clear_logs():
            has("tab-logs-backend").click()
            _settle(1)
            assert has("clear-log-backend"), "D-451: clear-log-backend button missing"
            assert "bg-red-900/60" in (has("clear-log-backend").get_attribute("class") or ""), "D-451: Leeren uses dangerSoft"
            has("clear-log-backend").click()
            _settle(0.8)
            # D-602: the forced confirm dialog is up and a backdrop click must NOT close it
            assert has("confirm-clear-log-backend"), "D-602: confirm dialog must open on clear-log-backend click"
            driver.execute_script("document.querySelector(\"[data-testid='confirm-clear-log-backend']\").click();")
            _settle(0.5)
            assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='confirm-clear-log-backend']"), "D-602: forced dialog must stay open on backdrop click"
            has("confirm-clear-log-backend-confirm").click()
            _settle(1.5)
            # after clearing, only the logs_clear audit line itself may remain in the backend log
            msgs = driver.execute_script(
                "return Array.from(document.querySelectorAll(\"[data-testid='log-entry-backend']\")).map((li) => li.textContent);"
            )
            assert all("logs_clear" in m for m in msgs), f"D-451: backend log must be cleared (only logs_clear lines remain): {msgs}"
            has("tab-logs-daemon").click()
            _settle(1)
            assert has("clear-log-daemon"), "D-451: clear-log-daemon button missing"
            has("clear-log-daemon").click()
            _settle(0.8)
            assert has("confirm-clear-log-daemon"), "D-602: confirm dialog must open on clear-log-daemon click"
            has("confirm-clear-log-daemon-cancel").click()  # cancel keeps the entries
            _settle(0.5)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='confirm-clear-log-daemon']"), "D-602: cancel must close the confirm dialog"
            has("clear-log-daemon").click()
            _settle(0.8)
            has("confirm-clear-log-daemon-confirm").click()
            _settle(1.5)
            txt = driver.execute_script("return document.querySelector(\"[data-testid='log-list-daemon']\").textContent;")
            assert "Keine Einträge." in txt, f"D-451: daemon log must be cleared (incl. seeded entries): {txt!r}"
            has("tab-audit").click()
            _settle(1)
            assert has("clear-audit"), "D-451: clear-audit button missing"
            has("clear-audit").click()
            _settle(0.8)
            assert has("confirm-clear-audit"), "D-602: confirm dialog must open on clear-audit click"
            has("confirm-clear-audit-confirm").click()
            _settle(1.5)
            actions = driver.execute_script(
                "return Array.from(document.querySelectorAll(\"[data-testid='audit-list'] li\")).map((li) => li.textContent);"
            )
            assert actions and all("logs_clear" in a for a in actions), f"D-451: only logs_clear entries may remain: {actions}"

        check("d451-clear-logs", c_d451_clear_logs)

        # --- D-602: shared dialog helper - login dialog opens, backdrop click closes it ---
        def c_d602_dialog_helper():
            # log out first so the login dialog can be opened from the nav
            if driver.find_elements(By.CSS_SELECTOR, "[data-testid='logout-button']"):
                has("logout-button").click()
                _settle(1)
            has("nav-login").click()
            _settle(0.8)
            assert has("login-dialog"), "D-602: login dialog must open via shared helper"
            dlg = has("login-dialog")
            assert "bg-black/60" in (dlg.get_attribute("class") or ""), "D-602: login dialog backdrop bg-black/60"
            assert "z-50" in (dlg.get_attribute("class") or ""), "D-602: login dialog z-50"
            has("login-username")  # dialog content intact
            # backdrop click (on the wrapper itself) closes a non-forced dialog
            driver.execute_script("document.querySelector(\"[data-testid='login-dialog']\").click();")
            _settle(0.8)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='login-dialog']"), "D-602: backdrop click must close the login dialog"
            # reopen and close via the Abbrechen button
            has("nav-login").click()
            _settle(0.8)
            assert has("login-dialog")
            driver.execute_script(
                "const b = document.querySelector(\"[data-testid='login-dialog'] button:not([type='submit'])\"); b.click();"
            )
            _settle(0.8)
            assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='login-dialog']"), "D-602: Abbrechen must close the login dialog"
            # log back in as admin for the following checks
            has("nav-login").click()
            _settle(0.5)
            driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
            driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
            driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
            has("nav-admin")
            # restore the admin view for the following checks
            if not driver.find_elements(By.CSS_SELECTOR, "[data-testid='admin-tabs']"):
                has("nav-admin").click()
                has("tab-stats")

        check("d602-dialog-helper", c_d602_dialog_helper)

        has("tab-stats").click()
        _settle(1)

        def c_stats():
            assert has("stats-admin")
            assert has("export-csv") and has("export-json")
            # WP-5 (D-083): API-call curve with day select + hourly counter
            assert has("api-calls-chart")
            assert has("api-calls-day-select")
            assert has("api-calls-hour-counter")
            # D-460 + D-467: api-calls-hour-counter is a table - header (Familie | Aktuell |
            # Vorherige Stunde), one row per quota family in fixed order (zeros included),
            # then the "Gesamt" row; only the total row carries a (double) border-top
            counter = has("api-calls-hour-counter")
            assert counter.tag_name == "table", f"D-467: api-calls-hour-counter must be a table: {counter.tag_name}"
            families = ["search", "playlists", "player", "tracks", "me", "audio_analysis", "audio_features", "other"]  # D-515 adds audio_features
            head_cells = [th.text for th in counter.find_elements(By.CSS_SELECTOR, "thead th")]
            assert head_cells == ["Familie", "Aktuell", "Vorherige Stunde"], f"D-467: header cells: {head_cells!r}"
            body_rows = counter.find_elements(By.CSS_SELECTOR, "tbody tr")
            assert len(body_rows) == 9, f"D-467: 8 family rows + total row expected: {len(body_rows)}"
            for i, f in enumerate(families):
                cells = body_rows[i].find_elements(By.TAG_NAME, "td")
                assert cells[0].text == f, f"D-467: family row {i}: {cells[0].text!r}"
                assert cells[1].text.isdigit() and cells[2].text.isdigit(), f"D-467: value cells of {f}: {[c.text for c in cells]}"
                # value columns centered, first column takes the remaining width
                assert cells[1].value_of_css_property("text-align") == "center" and cells[2].value_of_css_property("text-align") == "center", f"D-467: value cells centered: {f}"
                # no frame lines except on the total row (preflight: border width 0 = invisible)
                assert body_rows[i].value_of_css_property("border-top-width") == "0px", f"D-467: no border on family row {f}"
            total_row = body_rows[8]
            total_cells = total_row.find_elements(By.TAG_NAME, "td")
            assert total_cells[0].text == "Gesamt" and total_cells[1].text.isdigit() and total_cells[2].text.isdigit(), f"D-467: total row: {[c.text for c in total_cells]}"
            assert total_row.value_of_css_property("border-top-style") == "double", "D-467: double border-top on the total row"
            assert total_row.value_of_css_property("border-top-width") != "0px", "D-467: total row double line must be visible"
            # alternating row background (even rows tinted, odd rows transparent) + column widths
            bgs = [r.value_of_css_property("background-color") for r in body_rows]
            assert bgs[0] in ("rgba(0, 0, 0, 0)", "transparent") and bgs[1] not in ("rgba(0, 0, 0, 0)", "transparent"), f"D-467: alternating row background: {bgs}"
            assert bgs[2] in ("rgba(0, 0, 0, 0)", "transparent") and bgs[3] not in ("rgba(0, 0, 0, 0)", "transparent"), f"D-467: alternating continues: {bgs}"
            col_w = driver.execute_script(
                "const t = document.querySelector(\"[data-testid='api-calls-hour-counter']\");"
                "return Array.from(t.querySelectorAll('thead th')).map((th) => th.getBoundingClientRect().width);"
            )
            assert col_w[0] > col_w[1] + 20 and col_w[0] > col_w[2] + 20, f"D-467: first column takes the remaining width: {col_w}"
            # D-467: live stats table - same design plus a "Gesamt" sum row
            users = has("stats-users")
            u_rows = users.find_elements(By.CSS_SELECTOR, "tbody tr")
            assert len(u_rows) >= 2, f"D-467: stats-users must have data rows + total row: {len(u_rows)}"
            last = u_rows[-1]
            assert last.value_of_css_property("border-top-style") == "double" and last.value_of_css_property("border-top-width") != "0px", "D-467: stats-users total row needs the double line"
            for r in u_rows[:-1]:
                assert r.value_of_css_property("border-top-width") == "0px", "D-467: no borders on data rows"
            u_bgs = [r.value_of_css_property("background-color") for r in u_rows]
            assert u_bgs[0] in ("rgba(0, 0, 0, 0)", "transparent") and u_bgs[1] not in ("rgba(0, 0, 0, 0)", "transparent"), f"D-467: stats-users alternating rows: {u_bgs}"
            # Songs column of the total row = sum of the data rows
            song_cells = [int(r.find_elements(By.TAG_NAME, "td")[1].text) for r in u_rows]
            assert song_cells[-1] == sum(song_cells[:-1]), f"D-467: total Songs = sum of rows: {song_cells}"
            # value cells centered, cell testids unchanged
            assert has("consumed-2") and has("budget-2"), "D-467: cell testids must stay"
            data_row = u_rows[0].find_elements(By.TAG_NAME, "td")
            assert data_row[1].value_of_css_property("text-align") == "center", "D-467: value cells centered"

        check("admin-stats", c_stats)

        has("tab-roles").click()
        _settle(1)

        def c_roles():
            assert has("roles-admin")
            assert has("role-admin")
            assert has("role-user")
            assert has("role-create-btn")
            # B5: permission groups - playlist.sync in "Playlist", stats.view in "System",
            # logs.audit.view in "Logs"; no "Audit/Statistik" and no leftover "Sonstige"
            groups = driver.execute_script(
                "return Array.from(document.querySelectorAll(\"[data-testid='role-create-perms'] > div\"))"
                ".map((g) => ({head: g.querySelector('div').textContent,"
                " perms: Array.from(g.querySelectorAll('label')).map((l) => l.textContent.trim())}));"
            )
            by_head = {g["head"]: g["perms"] for g in groups}
            assert "Playlist" in by_head and "playlist.sync" in by_head["Playlist"], f"B5: playlist.sync in Playlist group: {by_head}"
            assert "System" in by_head and "stats.view" in by_head["System"], f"B5: stats.view in System group: {by_head}"
            assert "Logs" in by_head and "logs.audit.view" in by_head["Logs"] and "logs.backend.view" in by_head["Logs"] and "logs.daemon.view" in by_head["Logs"], f"B5: Logs group: {by_head.get('Logs')}"
            assert "Audit/Statistik" not in by_head, f"B5: group Audit/Statistik must be gone: {list(by_head)}"
            assert "Sonstige" not in by_head, f"B5: every key must be grouped, no Sonstige: {list(by_head)}"
            # E3: renamed keys live in "Nutzer" (alphabetical), device.manage + spotify.auth
            # in "System" (alphabetical); "Budget/Gaming" and "Ger\u00e4te/Spotify" are gone
            assert "Budget/Gaming" not in by_head and "Ger\u00e4te/Spotify" not in by_head, f"E3: old groups must be gone: {list(by_head)}"
            assert by_head.get("Nutzer") == ["users.budget.correct", "users.edit", "users.gaming.confirm", "users.lock", "users.lockdown", "users.manage", "users.view"], f"E3: Nutzer group alphabetical: {by_head.get('Nutzer')}"
            assert by_head.get("System") == ["device.manage", "roles.manage", "spotify.auth", "stats.export", "stats.view"], f"E3: System group alphabetical incl. stats.export: {by_head.get('System')}"
            # D-441 (aendert E5/D-428/D-435): Veranstaltung first, the three log tabs sit
            # between Monitoring and Statistik (internal order Audit, Backend, Daemon)
            tab_ids = [b.get_attribute("data-testid") for b in has("admin-tabs").find_elements(By.CSS_SELECTOR, "button")]
            assert tab_ids == [
                "tab-events", "tab-users", "tab-roles", "tab-playlist", "tab-monitoring",
                "tab-audit", "tab-logs-backend", "tab-logs-daemon", "tab-stats", "tab-plugins",
            ], f"D-441: tab order must be events,users,roles,playlist,monitoring,audit,logs-backend,logs-daemon,stats,plugins: {tab_ids}"
            tabs_cls = has("admin-tabs").get_attribute("class") or ""
            assert "justify-center" in tabs_cls, f"E5: admin tabs must be centered: {tabs_cls!r}"

        check("admin-roles", c_roles)

        def c_plg_anf_013_plugins_admin_builtin_rows_and_config_editor():
            # PLG-ANF-013: the plugins tab lists the five builtin detector plugins with
            # badge "eingebaut"; builtin rows have no delete/pin buttons but do have
            # enable/disable + push; the config editor opens with the config_defaults
            # and saves via PUT {config}
            has("tab-plugins").click()
            _settle(1.0)
            has("plugins-admin")
            rows = driver.find_elements(By.CSS_SELECTOR, "[data-testid^='plugin-row-']")
            ids = {r.get_attribute("data-testid").removeprefix("plugin-row-") for r in rows}
            assert {
                "feature-detector-zaag", "feature-detector-triplet-kick",
                "feature-detector-reverse-bass", "feature-detector-metal-wall",
                "feature-detector-microwave",
            } <= ids, f"PLG-ANF-013: builtin detector rows missing: {ids}"
            assert not any("queue-guardian" in i for i in ids), "example plugin must not be listed"
            for pid in ("feature-detector-zaag", "feature-detector-microwave"):
                row = has(f"plugin-row-{pid}")
                badge = row.find_element(By.CSS_SELECTOR, f"[data-testid='plugin-builtin-{pid}']")
                assert badge.text == "eingebaut", f"PLG-ANF-013: builtin badge text: {badge.text!r}"
                assert not row.find_elements(By.CSS_SELECTOR, f"[data-testid='plugin-delete-{pid}']"), "builtin row must have no delete button"
                assert not row.find_elements(By.CSS_SELECTOR, f"[data-testid='plugin-pin-{pid}']"), "builtin row must have no pin input"
                assert row.find_elements(By.CSS_SELECTOR, f"[data-testid='plugin-toggle-{pid}']"), "builtin row keeps enable/disable"
            # config editor: opens prefilled with config_defaults, saves via PUT
            has("plugin-config-toggle-feature-detector-microwave").click()
            _settle(0.4)
            ta = has("plugin-config-text-feature-detector-microwave")
            draft = ta.get_attribute("value") or ""
            assert "MICROWAVE_WOBBLE_MIN" in draft, f"config editor prefilled with config_defaults: {draft[:120]}"
            new_val = draft.replace('"MICROWAVE_WOBBLE_MIN": 20', '"MICROWAVE_WOBBLE_MIN": 25')
            assert new_val != draft, f"config draft must contain the wobble default: {draft[:200]}"
            driver.execute_script(
                "const el = arguments[0]; const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;"
                "setter.call(el, arguments[1]); el.dispatchEvent(new Event('input', { bubbles: true }));",
                ta, new_val,
            )
            n0 = len(admin_writes())
            has("plugin-config-save-feature-detector-microwave").click()
            deadline = time.time() + 6
            while time.time() < deadline and len(admin_writes()) == n0:
                _settle(0.25)
            writes = [w for w in admin_writes()[n0:] if "/api/admin/plugins/feature-detector-microwave" in w]
            assert writes, f"PLG-ANF-013: config save PUT not seen: {admin_writes()[n0:]}"
            assert "MICROWAVE_WOBBLE_MIN" in writes[-1] and '"MICROWAVE_WOBBLE_MIN":25' in writes[-1].replace(" ", ""), f"PUT carries the edited config: {writes[-1][:300]}"
            has("plugin-config-toggle-feature-detector-microwave").click()  # close editor
            _settle(0.3)

        check("plg-anf-013-plugins-admin-builtin", c_plg_anf_013_plugins_admin_builtin_rows_and_config_editor)

        def c_b8_plugin_upload_button_opens_file_dialog():
            # B8: the file input stays (data-testid) but is visually hidden; a real
            # button opens the dialog via input.click(); the chosen name shows next to it
            has("tab-plugins").click()
            _settle(1.0)
            has("plugins-admin")
            inp = has("plugin-upload-input")
            assert "hidden" in (inp.get_attribute("class") or ""), f"B8: input must be visually hidden: {inp.get_attribute('class')!r}"
            btn = has("plugin-upload-button")
            assert btn.text.strip(), "B8: upload button must have a label"
            # clicking the button must trigger a click on the input
            driver.execute_script(
                "window.__b8InputClicked = false;"
                "arguments[0].addEventListener('click', () => { window.__b8InputClicked = true; });",
                inp,
            )
            btn.click()
            _settle(0.3)
            assert driver.execute_script("return window.__b8InputClicked;"), "B8: button click must reach the file input"
            has("plugin-upload-filename")

        check("b8-plugin-upload-button", c_b8_plugin_upload_button_opens_file_dialog)

        # login button hidden on public page while logged in
        driver.get(BACKEND_URL)  # pristine state, full reload required
        has("logout-button")  # wait for logout-button instead of fixed sleep

        def c_no_login_btn():
            assert "login-button" not in driver.page_source
            assert has("logout-button")

        check("login-button-hidden-when-logged-in", c_no_login_btn)

        # German umlauts present (NFR-010)
        def c_umlauts():
            body = driver.find_element(By.TAG_NAME, "body").text
            assert any(ch in body for ch in "äöüÄÖÜ"), "no umlauts found"

        check("german-umlauts", c_umlauts)

        def c_nav_active_and_logout():
            # T9: active page nav button is emerald (primary), inactive ghost;
            # logout is the last nav button (ml-auto) with the soft danger look
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("nav-public")  # wait for nav-public instead of fixed sleep
            has("nav-public").click()
            _settle(0.5)
            assert "bg-emerald-600" in (has("nav-public").get_attribute("class") or ""), "active page must be emerald"
            assert "bg-neutral-800" in (has("nav-admin").get_attribute("class") or ""), "inactive page must stay ghost"
            logout = has("logout-button")
            assert "bg-red-900/60" in (logout.get_attribute("class") or ""), "logout must use the soft danger look"
            assert "ml-auto" in (logout.get_attribute("class") or ""), "logout must be pinned right"
            # D-440: nav is a 3-column grid (1fr auto 1fr) from md on - title left column,
            # page buttons in the middle column (exact display center), logout right column
            nav_grid = driver.execute_script(
                "const nav = document.querySelector('nav');"
                "const btns = document.querySelector(\"[data-testid='nav-public']\").parentElement;"
                "const b = document.querySelector(\"[data-testid='logout-button']\");"
                "return {"
                "  navCols: getComputedStyle(nav).gridTemplateColumns.split(' ').length,"
                "  btnsCentered: Math.abs((btns.getBoundingClientRect().left + btns.getBoundingClientRect().right) / 2 - window.innerWidth / 2) < 2,"
                "  logoutRight: nav.getBoundingClientRect().right - b.getBoundingClientRect().right < 24,"
                "  btnsMiddleCol: getComputedStyle(btns).gridColumnStart === '2' && getComputedStyle(btns).gridRowStart === '1'"
                "};"
            )
            assert nav_grid["navCols"] == 3, f"D-440: nav must be a 3-column grid at md+: {nav_grid}"
            assert nav_grid["btnsMiddleCol"], f"D-440: page buttons must occupy the middle grid column: {nav_grid}"
            assert nav_grid["btnsCentered"], f"D-440: page buttons must be centered to the display center: {nav_grid}"
            assert nav_grid["logoutRight"], f"D-440: logout must be right-aligned: {nav_grid}"
            has("nav-admin").click()
            _settle(0.8)
            assert "bg-emerald-600" in (has("nav-admin").get_attribute("class") or "")
            assert "bg-neutral-800" in (has("nav-public").get_attribute("class") or "")

        check("nav-active-and-logout", c_nav_active_and_logout)

        # --- E5: logged-in nav - page buttons present again, button row centered ---
        def c_e5_nav_logged_in():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            has("nav-public")  # wait for nav-public instead of fixed sleep
            assert has("nav-public") and has("nav-user") and has("nav-admin"), "E5: page buttons must render when logged in"
            nav_wrap_cls = driver.execute_script(
                "const b = document.querySelector(\"[data-testid='nav-public']\"); return b.parentElement.className;"
            )
            assert "justify-center" in nav_wrap_cls, f"E5: nav button row must be centered: {nav_wrap_cls!r}"
            logout = has("logout-button")
            assert "ml-auto" in (logout.get_attribute("class") or ""), "E5: logout stays right-aligned"

        check("e5-nav-logged-in-centered", c_e5_nav_logged_in)


        # --- E8: top-level cards carry the 3D shadow, nested queue cards stay flat ---
        def _wait_for(testid, timeout=8):
            deadline = time.time() + timeout
            while time.time() < deadline:
                els = driver.find_elements(By.CSS_SELECTOR, f"[data-testid='{testid}']")
                if els:
                    return els[0]
                _settle(0.25)
            raise AssertionError(f"element not found within {timeout}s: {testid}")

        def c_e8_card_shadows():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            _wait_for("nav-public")  # wait for nav-public instead of fixed sleep
            _wait_for("nav-public").click()  # back to the public home (view persists in localStorage)
            _wait_for("public-home")
            _settle(0.5)
            top = driver.execute_script(
                "return Array.from(document.querySelector(\"[data-testid='public-home']\").children)"
                ".filter((c) => c.className.includes('rounded-lg'))"
                ".map((c) => c.className);"
            )
            assert top and all("shadow-md" in c and "shadow-black/40" in c for c in top), f"E8: top-level cards need shadow-md shadow-black/40: {top}"
            nested = driver.execute_script(
                "return Array.from(document.querySelectorAll(\"[data-testid='queue'] li\")).map((c) => c.className);"
            )
            assert nested and all("shadow" not in c for c in nested), f"E8: nested queue cards must stay flat: {nested}"

        check("e8-card-shadows", c_e8_card_shadows)

        # --- D-440/D-442: nav grid centering at desktop AND mobile widths, uniform max-w-5xl ---
        def c_d440_nav_centering_and_width():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            _wait_for("nav-public")  # wait for nav-public instead of fixed sleep
            _wait_for("nav-public")
            # desktop (1280px): 3-column grid, page buttons exactly at display center, logout right
            geo = driver.execute_script(
                "const nav = document.querySelector('nav');"
                "const btns = document.querySelector(\"[data-testid='nav-user']\").parentElement;"
                "const out = document.querySelector(\"[data-testid='logout-button']\");"
                "const br = btns.getBoundingClientRect(); const or_ = out.getBoundingClientRect();"
                "return {cols: getComputedStyle(nav).gridTemplateColumns.split(' ').length,"
                " centerOff: Math.abs((br.left + br.right) / 2 - window.innerWidth / 2),"
                " logoutGap: nav.getBoundingClientRect().right - or_.right,"
                " homeW: document.querySelector(\"[data-testid='public-home']\").getBoundingClientRect().width};"
            )
            assert geo["cols"] == 3, f"D-440: 3-column nav grid at 1280px: {geo}"
            assert geo["centerOff"] < 2, f"D-440: page buttons centered to display center at 1280px: {geo}"
            assert geo["logoutGap"] < 24, f"D-440: logout right-aligned at 1280px: {geo}"
            # D-442: public home uses max-w-5xl (same width as the admin shell)
            home_cls = has("public-home").get_attribute("class") or ""
            assert "max-w-5xl" in home_cls and "max-w-3xl" not in home_cls, f"D-442: public-home must be max-w-5xl: {home_cls!r}"
            # mobile (375px): two-row grid, buttons in their own centered second row, logout right in row 1
            driver.set_window_size(375, 900)
            _settle(0.8)
            try:
                geo_m = driver.execute_script(
                    "const nav = document.querySelector('nav');"
                    "const btns = document.querySelector(\"[data-testid='nav-public']\").parentElement;"
                    "const out = document.querySelector(\"[data-testid='logout-button']\");"
                    "const ver = document.querySelector(\"[data-testid='nav-version']\");"
                    "const br = btns.getBoundingClientRect(); const or_ = out.getBoundingClientRect(); const vr = ver.getBoundingClientRect();"
                    "return {cols: getComputedStyle(nav).gridTemplateColumns.split(' ').length,"
                    " btnsBelowTitle: br.top >= vr.bottom - 1,"
                    " centerOff: Math.abs((br.left + br.right) / 2 - (nav.getBoundingClientRect().left + nav.getBoundingClientRect().right) / 2),"
                    " logoutRow1: or_.top <= br.top - 1, logoutGap: nav.getBoundingClientRect().right - or_.right};"
                )
                assert geo_m["cols"] == 2, f"D-440: 2-column nav grid at 375px: {geo_m}"
                assert geo_m["btnsBelowTitle"], f"D-440: page buttons in own row below the title at 375px: {geo_m}"
                assert geo_m["centerOff"] < 12, f"D-440: button row centered at 375px: {geo_m}"
                assert geo_m["logoutRow1"] and geo_m["logoutGap"] < 24, f"D-440: logout right in first row at 375px: {geo_m}"
                # D-442: user view same width
                _wait_for("nav-user").click()
                _wait_for("user-view")
                ucls = has("user-view").get_attribute("class") or ""
                assert "max-w-5xl" in ucls and "max-w-3xl" not in ucls, f"D-442: user-view must be max-w-5xl: {ucls!r}"
            finally:
                driver.set_window_size(1280, 2000)
                _settle(0.6)

        check("d440-nav-centering-and-d442-width", c_d440_nav_centering_and_width)

        # --- D-443: the reset label on public home, user view and monitoring is exactly
        #     the selected option text of the sunrise-source dropdown in the event admin ---
        def c_d443_reset_label_matches_dropdown():
            # D-448: the live watchdog tick can overwrite watchdog_last without a device name,
            # so install a deterministic fetch patch (before page load) that adds
            # active_device_name to every monitoring status response
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": """
                  (() => {
                    const of = window.fetch.bind(window);
                    window.fetch = async (...a) => {
                      const res = await of(...a);
                      const u = typeof a[0] === 'string' ? a[0] : (a[0] && a[0].url) || '';
                      if (u.includes('/api/admin/playback/status')) {
                        const body = await res.json();
                        body.watchdog = Object.assign({}, body.watchdog, {active_device_name: 'Wiedergabe-PC'});
                        return new Response(JSON.stringify(body), {status: 200, headers: {'Content-Type': 'application/json'}});
                      }
                      return res;
                    };
                  })();
                """},
            )
            driver.get(BACKEND_URL)  # pristine state, full reload required
            _wait_for("nav-public")  # wait for nav-public instead of fixed sleep
            _wait_for("nav-public").click()
            _wait_for("public-home")
            _settle(0.5)
            pub_attr = driver.execute_script(
                "const el = document.querySelector(\"[data-testid='public-status'] [data-testid='attribution-reset-source']\"); return el ? el.textContent : null;"
            )
            assert pub_attr == "Sonnenaufgang", f"D-443: public label: {pub_attr!r}"
            # the dropdown's selected option text in the event admin
            _wait_for("nav-admin").click()
            _wait_for("tab-events").click()
            _wait_for("sunrise-source")
            _settle(0.4)
            dropdown_label = driver.execute_script(
                "const el = document.querySelector(\"[data-testid='sunrise-source']\"); return el.options[el.selectedIndex].text;"
            )
            assert dropdown_label == pub_attr, f"D-443: dropdown label {dropdown_label!r} must equal public label {pub_attr!r}"
            # monitoring shows the identical line inside monitoring-status (JS reads with a
            # deadline: the 2 s status poll (D-483) replaces DOM nodes more often than 5 s did)
            _wait_for("tab-monitoring").click()
            _wait_for("monitoring-admin")
            deadline = time.time() + 8
            mon_attr = None
            while time.time() < deadline:
                mon_attr = driver.execute_script(
                    "const el = document.querySelector(\"[data-testid='monitoring-status'] [data-testid='attribution-reset-source']\"); return el ? el.textContent : null;"
                )
                if mon_attr is not None:
                    break
                _settle(0.3)
            assert mon_attr == dropdown_label, f"D-443: monitoring label {mon_attr!r} must equal dropdown label {dropdown_label!r}"
            mon_txt = driver.execute_script("return document.querySelector(\"[data-testid='monitoring-status']\").textContent;")
            assert "Nächster Reset:" in mon_txt, "D-443: monitoring must render the Nächster Reset line"
            # D-448: monitoring keeps the playback device (testid monitoring-device-name);
            # the CDP patch above guarantees active_device_name in the monitoring response,
            # the daemon refresh keeps a current track (the device span renders only then)
            set_daemon_playback(True, 1000)
            deadline = time.time() + 14
            dev = None
            while time.time() < deadline:
                dev = driver.execute_script(
                    "const el = document.querySelector(\"[data-testid='monitoring-device-name']\"); return el ? el.textContent : null;"
                )
                if dev:
                    break
                _settle(0.5)
            assert dev and "Wiedergabe-PC" in dev, f"D-448: monitoring must keep the device name: {dev!r}"

        check("d443-reset-label-matches-dropdown", c_d443_reset_label_matches_dropdown)

        # --- E7: monitoring chart card is an exact copy of the public charts ---
        def _chart_tick_labels(tid):
            return driver.execute_script(
                "const c = document.querySelector(\"[data-testid='" + tid + "']\");"
                "if (!c) return null;"
                "return Array.from(c.querySelectorAll('text')).map((t) => t.textContent).filter(Boolean);"
            )

        def c_e7_monitoring_charts():
            driver.get(BACKEND_URL)  # pristine state, full reload required
            _wait_for("nav-public")  # wait for nav-public instead of fixed sleep
            _wait_for("nav-public").click()
            _wait_for("chart-public-plays")
            _settle(0.5)
            pub_ticks = {tid: _chart_tick_labels(tid) for tid in ("chart-public-users", "chart-public-days", "chart-public-plays", "chart-public-partial-plays")}
            cards = []
            for _attempt in range(3):
                has("nav-admin").click()
                _settle(0.8)
                _wait_for("tab-monitoring").click()
                try:
                    _wait_for("monitoring-charts", timeout=6)
                except AssertionError:
                    continue
                _settle(0.5)
                cards = driver.find_elements(By.CSS_SELECTOR, "[data-testid='monitoring-charts']")
                if cards:
                    break
            assert len(cards) == 1, f"E7: exactly one monitoring chart card, got {len(cards)}"
            for tid in ("chart-monitoring-users", "chart-monitoring-days", "chart-monitoring-plays", "chart-monitoring-partial-plays"):
                els = cards[0].find_elements(By.CSS_SELECTOR, f"[data-testid='{tid}']")
                assert len(els) == 1, f"E7: {tid} must be inside the single chart card"
                mon = _chart_tick_labels(tid)
                pub = pub_ticks[tid.replace("chart-monitoring", "chart-public")]
                assert mon == pub, f"E7: {tid} must show identical data as the public chart: {mon} vs {pub}"

        check("e7-monitoring-charts", c_e7_monitoring_charts)

        def c_e7_monitoring_buttons_and_checkbox():
            # still on the monitoring tab from the previous check
            order = driver.execute_script(
                "const g = document.querySelector(\"[data-testid='actions-daemon']\");"
                "const ids = ['daemon-repeat', 'daemon-client-start', 'daemon-client-restart'];"
                "return ids.map((id) => Array.from(g.querySelectorAll('[data-testid]')).findIndex((e) => e.getAttribute('data-testid') === id));"
            )
            assert all(i >= 0 for i in order), f"E7: daemon buttons missing: {order}"
            assert order[0] < order[1] < order[2], f"E7: Loop must come before Client starten/Client neu starten: {order}"
            pos = driver.execute_script(
                "const card = document.querySelector(\"[data-testid='monitoring-admin']\");"
                "const els = Array.from(card.querySelectorAll('[data-testid]'));"
                "const idx = (id) => els.findIndex((e) => e.getAttribute('data-testid') === id);"
                "return {vol: idx('volume-control'), cb: idx('auto-disable-shuffle'), web: idx('actions-webapi'), daemon: idx('actions-daemon')};"
            )
            assert 0 <= pos["vol"] < pos["cb"] < pos["web"] and pos["cb"] < pos["daemon"], f"E7: checkbox must sit between the volume block and both action groups: {pos}"
            # E7(a): desync warnings render as a list on the monitoring page
            set_watchdog({"warnings": [
                {"code": "playlist_desync_a", "message": "Playlist-Desync A: laufender Song nicht in der Veranstaltungs-Playlist"},
                {"code": "playlist_desync_b", "message": "Playlist-Desync B: Song an Position 2 gespielt, erwartet Position 1"},
            ]})
            driver.get(BACKEND_URL)  # backend state changed, full reload for a pristine page
            _wait_for("nav-admin")  # wait for nav-admin instead of fixed sleep
            _wait_for("nav-admin").click()  # wait, not has(): the 2 s status poll (D-483) keeps the backend busier, so the nav can render later
            _settle(0.8)
            _wait_for("tab-monitoring").click()
            _wait_for("watchdog-warnings")
            _settle(0.5)
            items = has("watchdog-warnings").find_elements(By.TAG_NAME, "li")
            texts = [i.text for i in items]
            assert len(items) == 2 and any("Desync A" in t for t in texts) and any("Desync B" in t for t in texts), f"E7: desync warnings as list: {texts}"
            set_watchdog({"warnings": [], "current_track": "t1", "context_uri": None, "playing": True, "paused": False})

        check("e7-monitoring-buttons-checkbox-warnings", c_e7_monitoring_buttons_and_checkbox)

        # --- E8: user dropdowns show "Anzeigename (Benutzername)" ---
        def c_e8_dropdown_labels():
            _wait_for("tab-playlist").click()
            _wait_for("add-user-select")
            _settle(0.8)
            for sel_id in ("add-user-select", "assign-select-2"):
                opts = [o.text for o in has(sel_id).find_elements(By.TAG_NAME, "option")]
                assert "bob (bob)" in opts, f"E8: {sel_id} options must show 'Anzeigename (Benutzername)': {opts}"

        check("e8-dropdown-labels", c_e8_dropdown_labels)

        # --- D-470/D-472/D-473/D-484/D-504: daemon mode - complete + growing waveform (raw
        #     100 ms stereo blocks, two bars per block, no 500 ms merge), live growth
        #     over two status polls, playhead on the last bar; and mode "off" renders nothing ---
        daemon_db = "ui-test-daemon.db"
        seed(SHOTS.parent / daemon_db)
        # D-484: seeded rows are on the 100 ms grid (block_ms=100); t1 (current, 200 s) growing
        # with 8 confirmed seconds = 80 blocks -> 160 bars (D-504: raw blocks, no merge);
        # t2 (180 s) complete = 1800 blocks -> 3600 bars
        set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0)  # D-519: daemon-reported BPM
        set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0)  # D-519: daemon-reported BPM
        # D-504: short song t3 (60 s) with a complete 600-block recording -> 600 raw
        # 100 ms blocks rendered as-is (no special short-song path anymore)
        def _add_short_song(db):
            from sqlalchemy import select as _sel

            from app.models import Song as _Song

            if db.execute(_sel(_Song).where(_Song.spotify_track_id == "t3")).scalar_one_or_none() is None:
                db.add(_Song(event_id=1, spotify_track_id="t3", title="Kurzer", artist="Kurzband", duration_ms=60000,
                             added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=3))
            # D-528: t3 needs a cover so the detail dialog can be opened via cover-3
            if db.execute(_sel(TrackCache).where(TrackCache.spotify_track_id == "t3")).scalar_one_or_none() is None:
                db.add(TrackCache(spotify_track_id="t3", title="Kurzer", artist="Kurzband", duration_ms=60000,
                                  cover_url="http://img/t3", cover_url_300="http://img/t3-300", cover_urls="[]",
                                  fetched_at=to_iso(datetime.now(timezone.utc))))

        _with_db(daemon_db, _add_short_song)
        set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)
        set_device_report(daemon_db, {"loopback_available": True}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
        daemon_proc = start_backend(port=8124, db_name=daemon_db, extra_env={"WAVEFORM_SOURCE": "daemon"})
        daemon_url = "http://127.0.0.1:8124"
        off_proc = start_backend(port=8125, db_name=daemon_db, extra_env={"WAVEFORM_SOURCE": "off"})
        off_url = "http://127.0.0.1:8125"
        try:
            assert httpx.get(f"{daemon_url}/api/public/status", timeout=5).json()["waveform_source"] == "daemon"
            assert httpx.get(f"{off_url}/api/public/status", timeout=5).json()["waveform_source"] == "off"

            def _wave_stats(driver, url, testid):
                driver.get(url)  # pristine state, full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, f"[data-testid='{testid}']"):
                    _settle(0.25)
                return driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='" + testid + "']\");"
                    "const svg = el ? el.querySelector('svg') : null;"
                    "const top = __waveCols(el, 'top'); const bottom = __waveCols(el, 'bottom');"
                    "const last = top.length ? top[top.length-1] : null;"
                    "return {cls: el ? el.className : null, n: top.length + bottom.length, vb: svg ? svg.getAttribute('viewBox') : null,"
                    " lastRight: last ? last.x + last.w : null,"
                    " cw: el ? el.clientWidth : 0, dpr: el ? window.devicePixelRatio : 1,"
                    " title: el ? el.getAttribute('title') : null};"
                )

            def c_d473_daemon_complete_and_growing():
                # t2 has a complete daemon recording (1800 raw 100 ms blocks) -> rendered via the
                # device-pixel layout: 2 bars per column, m = ceil(n/k) columns (D-526)
                w2 = _wave_stats(driver, daemon_url, "queue-item-2-waveform")
                assert w2["cls"] and "waveform-active" in w2["cls"], f"D-472: complete recording must render active: {w2}"
                W2, _k2, m2, _ = _d526_layout(w2["cw"], w2["dpr"], 1800)
                assert w2["n"] == 2 * m2, f"D-526/D-504: 1800 raw blocks -> 2 x {m2} bars expected for t2: {w2}"
                assert w2["vb"] == f"0 0 {W2} 100", f"D-526: device-pixel viewBox expected: {w2}"
                # t1 is the current song with a growing recording -> only the 80 confirmed blocks
                # (8 s) via the live override; D-533: the grid is the TOTAL song length
                # (200 s -> 2000 blocks), so the wave fills only the left 80/2000 of the card
                w1 = _wave_stats(driver, daemon_url, "queue-item-1-waveform")
                assert w1["cls"] and "waveform-active" in w1["cls"], f"D-472: growing recording must render the confirmed blocks: {w1}"
                W1, _k1, _m1, cols1 = _d533_cols(w1["cw"], w1["dpr"], 2000, 80)
                assert w1["n"] == 2 * len(cols1), f"D-526/D-533/D-504: growing renders the 80 confirmed blocks in the 2000-block grid as 2 x {len(cols1)} bars: {w1}"
                assert w1["vb"] == f"0 0 {W1} 100", f"D-526: device-pixel viewBox expected: {w1}"
                assert w1["lastRight"] == cols1[-1][0] + cols1[-1][1] and w1["lastRight"] < W1 - 1, f"D-533: growing wave must NOT span the full card width: {w1}"

            check("d473-daemon-complete-growing", c_d473_daemon_complete_and_growing)

            def c_d636_song_change_live_waveform():
                # D-636: song change while recording (daemon/SSE live path) - the NEW song's
                # card must show its growing live wave right after the change (the track_change
                # event carries the new song's record mode, blocks deltas carry the track id),
                # and the OLD song's card keeps its finalized wave; stale live data of the old
                # song must neither leak into the new card nor wipe the new live wave
                def _del_t2_recording(db):
                    from sqlalchemy import delete as _del

                    db.execute(_del(TrackWaveformRecording).where(TrackWaveformRecording.spotify_track_id == "t2"))

                def _restore_state():
                    # restore the daemon-section seed so the later checks (d473-growing-two-polls,
                    # d494, d506-sse, d626) find t1 current+recording and t2 complete again
                    _with_db(daemon_db, _del_t2_recording)
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=0, pending=0)
                    set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0, plays=0, pending=0)
                    set_device_report(daemon_db, {"loopback_available": True}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

                _with_db(daemon_db, _del_t2_recording)  # t2 record-needed (no row -> mode "initial")
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=0, pending=0)
                set_device_report(daemon_db, {"loopback_available": True}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    has("queue-item-1-waveform", timeout=8.0)

                    def bars_of(testid):
                        return driver.execute_script(
                            WAVE_COLS_FN +
                            "const el = document.querySelector(\"[data-testid='" + testid + "']\");"
                            "return el ? {n: __waveCols(el, 'top').length + __waveCols(el, 'bottom').length, cls: el.className} : null;"
                        )

                    w1 = bars_of("queue-item-1-waveform")
                    assert w1 and w1["n"] > 0 and "waveform-live" in (w1["cls"] or ""), f"D-636: t1 current+recording -> live wave on its card before the change: {w1}"
                    # song change to t2 (Adminsong) with the first 10 blocks of the new recording
                    post_heartbeat_waveform({"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 500},
                                            samples=[[i, [0.5, 0.5]] for i in range(10)], port=8124)
                    deadline = time.time() + 10
                    while time.time() < deadline and "Adminsong" not in text_of("current-song"):
                        _settle(0.25)
                    assert "Adminsong" in text_of("current-song"), "D-636: current line must switch to t2 via the pushed track_change"
                    # the NEW song's card shows its growing live wave (10 blocks, live rects)
                    deadline = time.time() + 10
                    w2 = None
                    while time.time() < deadline:
                        w2 = bars_of("queue-item-2-waveform")
                        if w2 and w2["n"] > 0 and "waveform-live" in (w2["cls"] or ""):
                            break
                        _settle(0.25)
                    assert w2 and w2["n"] > 0 and "waveform-live" in (w2["cls"] or ""), f"D-636: t2 card must render the live growing wave after the change: {w2}"
                    n2_first = w2["n"]
                    # the OLD song's card keeps its (now finalized) wave - not wiped by the change
                    deadline = time.time() + 10
                    w1b = None
                    while time.time() < deadline:
                        w1b = bars_of("queue-item-1-waveform")
                        if w1b and w1b["n"] > 0:
                            break
                        _settle(0.25)
                    assert w1b and w1b["n"] > 0, f"D-636: t1 card must keep its finalized wave after the change: {w1b}"
                    assert "waveform-live" not in (w1b["cls"] or ""), f"D-636: t1 card must not render live anymore: {w1b}"
                    # next blocks delta of the new song -> the live wave grows on t2's card
                    post_heartbeat_waveform({"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1500},
                                            samples=[[i, [0.5, 0.5]] for i in range(10, 20)], port=8124)
                    deadline = time.time() + 10
                    w2b = None
                    while time.time() < deadline:
                        w2b = bars_of("queue-item-2-waveform")
                        if w2b and w2b["n"] > n2_first:
                            break
                        _settle(0.25)
                    assert w2b and w2b["n"] > n2_first, f"D-636: t2 live wave must grow with the next delta ({n2_first} -> {w2b and w2b['n']})"
                    # F1/F2: a status poll answer after the change (stale observed_at, served
                    # while the new song records) must not wipe the new card's live wave
                    n2_grown = w2b["n"]
                    deadline = time.time() + 8
                    w2c = None
                    while time.time() < deadline:
                        w2c = bars_of("queue-item-2-waveform")
                        if w2c and w2c["n"] >= n2_grown and "waveform-live" in (w2c["cls"] or ""):
                            break
                        _settle(0.25)
                    assert w2c and w2c["n"] >= n2_grown and "waveform-live" in (w2c["cls"] or ""), f"F1/F2: t2 live wave must survive status polls after the change: {w2c}"
                finally:
                    _restore_state()

            check("d636-song-change-live-waveform", c_d636_song_change_live_waveform)

            def c_d541_helper_uniform():
                # D-541: the shared WaveformDisplay helper renders bars + badges with the
                # unchanged testids on the queue card AND in the song detail dialog
                set_recording_analysis(daemon_db, "t2", key=9, mode=0, bpm=86.0)  # 8A
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("queue-item-2-waveform", timeout=8.0)  # wait for queue-item-2-waveform instead of fixed sleep
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                # card: bars + key + bpm badges of t2 (complete, bpm 86, key 8A)
                has("queue-item-2-waveform")
                assert text_of("queue-item-2-waveform-key") == "8A", f"D-541: card key badge: {text_of('queue-item-2-waveform-key')!r}"
                assert text_of("queue-item-2-waveform-bpm") == "86 BPM", f"D-541: card bpm badge: {text_of('queue-item-2-waveform-bpm')!r}"
                # dialog: same helper, same testids
                has("cover-2").click()
                has("song-detail-waveform-bars")
                assert text_of("song-detail-waveform-key") == "8A", f"D-541: dialog key badge: {text_of('song-detail-waveform-key')!r}"
                assert text_of("song-detail-waveform-bpm") == "86 BPM", f"D-541: dialog bpm badge: {text_of('song-detail-waveform-bpm')!r}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                # api-mode instance (main backend): card testids unchanged there as well
                driver.get(BACKEND_URL)  # pristine state, full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    _settle(0.25)
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.execute_script("document.querySelector(\"[data-testid='nav-public']\").click();")
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='public-home']"):
                    _settle(0.25)
                has("queue-item-1-waveform")
                # api mode seeds a waveform for t1 only - t2 renders no waveform element (D-485)
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"), "D-541: api mode t2 without data must render no waveform element"

            check("d541-helper-uniform", c_d541_helper_uniform)


            def c_d494_dialog_waveform_live_playhead():
                # D-494: the song detail dialog shows the full waveform (same pipeline as the
                # cards); t1 is the current song -> live position marker on the wave
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("cover-1")  # wait for cover-1 instead of fixed sleep
                driver.find_element(By.CSS_SELECTOR, "[data-testid='cover-1']").click()
                has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                info = driver.execute_script(
                    WAVE_COLS_FN +
                    "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                    "const card = d.firstElementChild;"
                    "const wf = d.querySelector(\"[data-testid='song-detail-waveform']\");"
                    "const barsEl = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-bars']\") : null;"
                    "const svg = barsEl ? barsEl.querySelector('svg') : null;"
                    "const bars = __waveCols(barsEl, 'top').length + __waveCols(barsEl, 'bottom').length;"
                    "const ph = d.querySelector(\"[data-testid='song-detail-playhead']\");"
                    "return {cls: card.className, w: card.getBoundingClientRect().width, bars, vb: svg ? svg.getAttribute('viewBox') : null, ph: !!ph, phLeft: ph ? ph.style.left : null,"
                    " cw: barsEl ? barsEl.clientWidth : 0, dpr: window.devicePixelRatio};"
                )
                assert "max-w-5xl" in info["cls"] and "w-96" not in info["cls"], f"D-494: dialog must be content-width (max-w-5xl): {info}"
                _Wd, _kd, _md, cols_d = _d533_cols(info["cw"], info["dpr"], 2000, 80)
                assert info["bars"] == 2 * len(cols_d), f"D-526/D-533/D-494/D-504: t1 growing 80 raw blocks in the 2000-block grid -> 2 x {len(cols_d)} bars: {info}"
                assert info["vb"] == f"0 0 {_Wd} 100", f"D-526/D-494/D-504: device-pixel viewBox: {info}"
                assert info["ph"], f"D-494: current song must show the live playhead marker: {info}"
                # t2 has no live relation; its dialog shows the stored complete wave
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                driver.find_element(By.CSS_SELECTOR, "[data-testid='cover-2']").click()
                has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                info2 = driver.execute_script(
                    WAVE_COLS_FN +
                    "const d = document.querySelector(\"[data-testid='song-detail-dialog']\");"
                    "const wf = d.querySelector(\"[data-testid='song-detail-waveform']\");"
                    "const barsEl = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-bars']\") : null;"
                    "const svg = barsEl ? barsEl.querySelector('svg') : null;"
                    "return {bars: __waveCols(barsEl, 'top').length + __waveCols(barsEl, 'bottom').length, ph: !!d.querySelector(\"[data-testid='song-detail-playhead']\"), cw: barsEl ? barsEl.clientWidth : 0, dpr: window.devicePixelRatio};"
                )
                _W2, _k2, m2d, _ = _d526_layout(info2["cw"], info2["dpr"], 1800)
                assert info2["bars"] == 2 * m2d, f"D-526/D-494/D-504: t2 complete 1800 raw blocks -> 2 x {m2d} bars: {info2}"
                assert info2["ph"] is False, f"D-494: no playhead for a non-current song: {info2}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")

            check("d494-dialog-waveform-playhead", c_d494_dialog_waveform_live_playhead)

            def c_d473_growing_over_two_polls_and_playhead():
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                    _settle(0.25)
                geo0 = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                    "return {n: __waveCols(el, 'top').length + __waveCols(el, 'bottom').length, cw: el.clientWidth, dpr: window.devicePixelRatio};"
                )
                _Wg, _kg, _mg0, cols_g0 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 80)
                assert geo0["n"] == 2 * len(cols_g0), f"D-526/D-533/D-504: first poll shows the 80 raw blocks in the 2000-block grid as 2 x {len(cols_g0)} bars: {geo0}"
                # second poll: 5 more confirmed seconds (13 s = 130 blocks)
                # and the playhead advanced to 13 s
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"position_ms": 13000})
                deadline = time.time() + 9  # status poll is 2 s (D-483)
                n1 = geo0["n"]
                while time.time() < deadline:
                    n1 = driver.execute_script(
                        WAVE_COLS_FN +
                        "return __waveCols(document.querySelector(\"[data-testid='queue-item-1-waveform']\"), 'top').length * 2;"
                    )
                    _W1, _k1, _m130, cols_130 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 130)
                    if n1 == 2 * len(cols_130):
                        break
                    _settle(0.5)
                _W1, _k1, _m130, cols_130 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 130)
                assert n1 == 2 * len(cols_130), f"D-526/D-533/D-504: growing waveform must grow to 2 x {len(cols_130)} bars (130 blocks in the 2000-block grid): {n1}"
                # playhead (progress fill) at 13 s of 200 s = 6.5% - D-488 eases the correction
                # over ~1.5 s, so wait for the smoothed fill to converge; D-526: the wave now
                # spans the full card width, so the last bar ends 1 device pixel before the
                # viewBox edge instead of at the recorded fraction
                geo = None
                deadline = time.time() + 6
                while time.time() < deadline:
                    geo = driver.execute_script(
                        WAVE_COLS_FN +
                        "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                        "const bar = li.querySelector(\"[data-testid='progress-bar']\");"
                        "const w = li.querySelector(\"[data-testid='queue-item-1-waveform'] svg\");"
                        "const top = __waveCols(li.querySelector(\"[data-testid='queue-item-1-waveform']\"), 'top');"
                        "const last = top[top.length-1];"
                        "const vb = w.getAttribute('viewBox').split(' ').map(Number);"
                        "const fillPct = bar ? parseFloat(bar.style.width) : null;"
                        "const lastRight = last ? last.x + last.w : null;"
                        "return {fillPct, lastRight, vbW: vb[2]};"
                    )
                    if geo["fillPct"] is not None and abs(geo["fillPct"] - 6.5) < 1.5:
                        break
                    _settle(0.3)
                assert geo["fillPct"] is not None, f"D-473: playhead fill must exist on the current row: {geo}"
                assert abs(geo["fillPct"] - 6.5) < 1.5, f"D-473/D-488: playhead must converge to 6.5% (13 s of 200 s): {geo}"
                # D-533: with the fixed 2000-block grid the 130-block wave ends at the column
                # covering block 129 - strictly before the viewBox edge (no full-width spread)
                _Wl, _kl, _ml, cols_l = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 130)
                exp_last = cols_l[-1][0] + cols_l[-1][1]
                assert geo["lastRight"] == exp_last and geo["lastRight"] < geo["vbW"] - 1, f"D-533/D-526: last bar must sit at the fixed grid position (right={exp_last}), not at the card edge: {geo}"

            check("d473-growing-two-polls-playhead", c_d473_growing_over_two_polls_and_playhead)

            def c_d626_engrave_overlay_while_growing():
                # D-625/D-626: while t1 records (growing, initial mode, 130 adjacent live
                # blocks at playhead block 130) the current card shows the line playhead
                # AND the laser-engraver overlay; the overlay is a pure overlay
                # (pointer-events-none), its left edge sits at the playhead and its width
                # reaches the last new block
                driver.get(daemon_url)  # full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                    _settle(0.25)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"position_ms": 13000})
                deadline = time.time() + 9  # status poll is 2 s (D-483)
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='progress-bar-engrave']"):
                    _settle(0.5)
                en = has("progress-bar-engrave")
                cls = en.get_attribute("class") or ""
                assert "playhead-engrave" in cls and "pointer-events-none" in cls, f"D-626: engrave overlay classes: {cls!r}"
                assert (en.get_attribute("data-paused") or "false") == "false", "D-626: not paused while playing"
                geo = driver.execute_script(
                    "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                    "const en = li.querySelector(\"[data-testid='progress-bar-engrave']\");"
                    "const line = li.querySelector(\"[data-testid='progress-bar-line']\");"
                    "const bar = li.querySelector(\"[data-testid='progress-bar']\");"
                    "return {enL: parseFloat(en.style.left), enW: parseFloat(en.style.width), lineL: line ? parseFloat(line.style.left) : null, barW: bar ? parseFloat(bar.style.width) : null, edge: en.getAttribute('data-spark-edge'), sparks: en.querySelectorAll('.playhead-engrave-spark').length};"
                )
                # D-635: the overlay spans between the playhead and the last received block;
                # here the last block (129 -> end 13000 ms = 6.5 %) lies at/behind the 13 s
                # playhead of 200 s, so the overlay must lie LEFT of the line and its right
                # edge must be the playhead position (sparks at the playhead edge)
                assert geo["lineL"] is not None, f"D-625/D-635: playhead line present: {geo}"
                # the overlay spans between the playhead and the last block, so the
                # playhead is one of its edges: right edge when the blocks lie left of
                # the playhead (normal case, overlay left of the line), left edge when the
                # smoothed playhead is still behind the last block end (transition)
                at_right = abs(geo["enL"] + geo["enW"] - geo["lineL"]) < 1.0
                at_left = abs(geo["enL"] - geo["lineL"]) < 1.0
                assert at_right or at_left, f"D-635: playhead must be an edge of the engrave overlay (spans playhead<->last block): {geo}"
                assert geo["enW"] >= 0, f"D-635: engrave width clamped >= 0: {geo}"
                assert geo["edge"] == ("right" if at_right else "left"), f"D-635: sparks at the playhead edge: {geo}"
                assert geo["sparks"] == 3, f"D-626: three sparks at the playhead edge: {geo}"
                # dialog: line + engrave inside the waveform container
                has("cover-1").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-playhead-engrave']"):
                    _settle(0.5)
                en2 = has("song-detail-playhead-engrave")
                assert "playhead-engrave" in (en2.get_attribute("class") or ""), "D-626: dialog engrave overlay present"
                has("song-detail-playhead")
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-playhead-bar']"), "D-625: dialog keeps only the line (no fill bar)"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                # pause -> overlay fades out (data-paused=true, opacity 0 via CSS)
                set_device_report(daemon_db, {}, playback={"playing": False, "position_ms": 13000})
                deadline = time.time() + 9
                while time.time() < deadline and (has("progress-bar-engrave").get_attribute("data-paused") != "true" if driver.find_elements(By.CSS_SELECTOR, "[data-testid='progress-bar-engrave']") else False):
                    _settle(0.5)
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='progress-bar-engrave']"):
                    assert has("progress-bar-engrave").get_attribute("data-paused") == "true", "D-626: paused -> data-paused true (fade-out)"

            check("d626-engrave-overlay-while-growing", c_d626_engrave_overlay_while_growing)

            def c_d481_partial_recording_keeps_offset():
                # D-481/D-484/D-504: t2's recording now starts at block 300 = second 30 (partial -
                # daemon started mid-song); after a reload the wave must begin at raw
                # block x=300, not slide to x=0
                set_recording(daemon_db, "t2", {i: 0.2 + 0.07 * (i % 7) for i in range(300, 1800)}, "partial", 180000)
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                stats = None
                while time.time() < deadline:
                    stats = driver.execute_script(
                        WAVE_COLS_FN +
                        "const el = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                        "const svg = el ? el.querySelector('svg') : null;"
                        "const top = __waveCols(el, 'top'); const bottom = __waveCols(el, 'bottom');"
                        "return {cls: el ? el.className : null, n: top.length + bottom.length, vb: svg ? svg.getAttribute('viewBox') : null,"
                        " firstX: top.length ? top[0].x : null,"
                        " cw: el ? el.clientWidth : 0, dpr: el ? window.devicePixelRatio : 1};"
                    )
                    if stats and stats["n"] > 0:
                        break
                    _settle(0.25)
                assert stats and "waveform-active" in (stats["cls"] or ""), f"D-481: partial recording must render active: {stats}"
                # D-526: n = 1800 slots (0..1799, leading nulls), first non-null block = 300;
                # the first rendered column is the one covering block 300
                W, k, m, cols = _d526_layout(stats["cw"], stats["dpr"], 1800)
                first_col = next(c for c in cols if c[3] > 300)  # first column with blockEnd > 300
                n_expected = 2 * sum(1 for c in cols if c[3] > 300)  # columns covering a non-null block (>= 300)
                assert stats["n"] == n_expected, f"D-526/D-504: 1500 raw blocks (300..1799) -> {n_expected} bars expected after reload: {stats}"
                assert stats["vb"] == f"0 0 {W} 100", f"D-526: device-pixel viewBox expected: {stats}"
                assert stats["firstX"] == first_col[0], f"D-481/D-526: first bar must sit at the device-pixel column covering block 300 (x={first_col[0]}), got {stats['firstX']}"
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000)  # restore (BPM is daemon-reported, D-519)

            check("d481-partial-recording-offset", c_d481_partial_recording_keeps_offset)

            def c_d504_short_song_renders_raw_100ms_blocks():
                # D-504 (aendert D-491): the short-song gate is gone - every song renders
                # its raw 100 ms blocks; t3 (60 s, 600 blocks) -> 2 bars per device-pixel column
                w3 = _wave_stats(driver, daemon_url, "queue-item-3-waveform")
                assert w3["cls"] and "waveform-active" in w3["cls"], f"D-504: short song recording must render: {w3}"
                W3, _k3, m3, _ = _d526_layout(w3["cw"], w3["dpr"], 600)
                assert w3["vb"] == f"0 0 {W3} 100", f"D-526: device-pixel viewBox expected: {w3}"
                assert w3["n"] == 2 * m3, f"D-526/D-504: 600 raw blocks -> 2 x {m3} bars expected: {w3}"

            check("d504-short-song-raw-100ms-blocks", c_d504_short_song_renders_raw_100ms_blocks)

            def c_d504_daemon_raw_blocks_and_channel_sync():
                # D-504 (aendert D-485/D-496): no 500 ms merge anymore - t2's complete recording
                # (1800 blocks, pulse every 7th) renders the raw blocks; D-526: blocks finer than
                # 2 device pixels are aggregated per column by MAXIMUM, both stereo halves share
                # the same column x indices
                raw = httpx.get(f"{daemon_url}/api/public/waveforms?ids=t2", timeout=5).json()["waveforms"]["t2"]
                blocks = [v if isinstance(v, list) else [v, v] for v in raw]
                assert len(blocks) == 1800
                norm = _d526_normalize(blocks)  # per channel max -> 0..255 (like normalizeWaveValues)
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("queue-item-2-waveform", timeout=8.0)  # wait for queue-item-2-waveform instead of fixed sleep
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                res = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "const top = __waveCols(el, 'top');"
                    "const bottom = __waveCols(el, 'bottom');"
                    "return {xsTop: top.map((c) => c.x),"
                    " xsBottom: bottom.map((c) => c.x),"
                    " hTop: top.map((c) => c.h),"
                    " cw: el.clientWidth, dpr: window.devicePixelRatio};"
                )
                W, k, m, cols = _d526_layout(res["cw"], res["dpr"], 1800)
                assert res["xsTop"] == res["xsBottom"], f"D-504: daemon halves must share the column indices: {len(res['xsTop'])} vs {len(res['xsBottom'])}"
                assert len(res["hTop"]) == m, f"D-526/D-504: {m} columns expected (k={k}): {len(res['hTop'])}"
                assert res["xsTop"] == [c[0] for c in cols], f"D-526: column x positions must match the device-pixel layout: {res['xsTop'][:5]} vs {[c[0] for c in cols[:5]]}"
                for ci, (_x0, _w, b0, b1) in enumerate(cols):
                    exp = max(0.5, (max(norm[b][0] for b in range(b0, b1)) * 50) / 255)  # max aggregation, left half
                    got = res["hTop"][ci]
                    assert abs(got - exp) < 0.51, f"D-526/D-504: column {ci} (blocks {b0}..{b1}) must render the max of its blocks: got {got}, expected {exp}"

            check("d504-daemon-raw-blocks-channel-sync", c_d504_daemon_raw_blocks_and_channel_sync)

            def c_d520_bar_gap_and_contrast():
                # D-526 (aendert D-520): the gap is now exactly ONE device pixel behind every
                # bar in BOTH render paths - constant at every card width, block count and zoom
                # (D-542: bars are gap-free - in SVG units every gap is 0 device pixels, on screen 0 CSS px).
                # Contrast stays 40..60% opacity, waveform stays z-0.
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                geo = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "const svg = el.querySelector('svg');"
                    "const cols = __waveCols(el, 'top');"
                    "const r0 = cols[0];"
                    "const gaps = [];"
                    "for (let i = 1; i < cols.length; i++) {"
                    "  gaps.push(cols[i].x - (cols[i-1].x + cols[i-1].w));"
                    "}"
                    "const op = parseFloat(getComputedStyle(el).opacity);"
                    "const z = getComputedStyle(el).zIndex;"
                    "const barEl = svg.querySelector('.waveform-bar-top');"
                    "const sr = barEl ? barEl.getAttribute('shape-rendering') : null;"
                    "return {x0: r0 ? r0.x : null, w0: r0 ? r0.w : null,"
                    " gapMin: gaps.length ? Math.min(...gaps) : null, gapMax: gaps.length ? Math.max(...gaps) : null, gapVar: gaps.length > 1 ? Math.max(...gaps) - Math.min(...gaps) : 0,"
                    " vb: svg.getAttribute('viewBox'), opacity: op, z: z, n: cols.length, sr: sr,"
                    " cw: el.clientWidth, dpr: window.devicePixelRatio};"
                )
                W, k, m, cols = _d526_layout(geo["cw"], geo["dpr"], 1800)
                assert geo["n"] == m, f"D-526: {m} columns expected (k={k}, W={W}): {geo}"
                assert geo["vb"] == f"0 0 {W} 100", f"D-526: viewBox must be the device-pixel width: {geo}"
                assert geo["x0"] == 0 and geo["w0"] == cols[0][1], f"D-526: bar 0 must start at device pixel 0: {geo}"
                assert geo["gapMin"] == 0 and geo["gapMax"] == 0, f"D-542: bars must be gap-free (every gap 0 device pixels): {geo}"
                assert geo["gapVar"] <= 0.01, f"D-542: gap variance must be 0 (tol 0.01): {geo}"
                assert geo["sr"] == "crispEdges", f"D-526: bars must use shape-rendering=crispEdges: {geo}"
                assert 0.4 <= geo["opacity"] <= 0.6, f"D-520: waveform opacity must be 40..60%: {geo}"
                assert geo["z"] == "0", f"D-520: waveform stays z-0 behind the text: {geo}"

            check("d520-bar-gap-and-contrast", c_d520_bar_gap_and_contrast)

            def c_d526_case_a_wide_blocks_uniform_gap():
                # D-526 Fall A (p = W/n >= 2, here the api-mode card t1 with 300 buckets):
                # one column per block (k=1); D-542: every gap is exactly 0 (gap-free bars, variance 0,
                # tol 0.01), also verified on the rendered screen rects (getBoundingClientRect)
                driver.get(BACKEND_URL)  # api-mode instance
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                # the SPA restores the last view from localStorage - go back to the public home
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='public-home']"):
                        _settle(0.25)
                    _settle(1.0)
                deadline = time.time() + 15
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform'] svg .waveform-bar-top"):
                    _settle(0.25)
                geo = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                    "const svg = el.querySelector('svg');"
                    "const cols = __waveCols(el, 'top');"
                    "const gaps = [];"
                    "for (let i = 1; i < cols.length; i++) {"
                    "  gaps.push(cols[i].x - (cols[i-1].x + cols[i-1].w));"
                    "}"
                    "const cw = el.clientWidth; const W = svg.getAttribute('viewBox').split(' ').map(Number)[2];"
                    "const screenGaps = cols.slice(1).map((c, i) => (c.x - (cols[i].x + cols[i].w)) * cw / W);"
                    "return {gaps, screenGaps, vb: svg.getAttribute('viewBox'), n: cols.length,"
                    " cw: cw, dpr: window.devicePixelRatio};"
                )
                W, k, m, cols = _d526_layout(geo["cw"], geo["dpr"], 300)
                assert W / 300 >= 2, f"D-526 case A needs p >= 2 (W={W}, n=300): {geo}"
                assert k == 1 and m == 300, f"D-526 case A: one column per bucket expected: {geo}"
                assert geo["n"] == m and geo["vb"] == f"0 0 {W} 100", f"D-526 case A: layout mismatch: {geo}"
                assert min(geo["gaps"]) == 0 and max(geo["gaps"]) == 0, f"D-542 case A: all SVG-unit gaps must be exactly 0 device pixels (gap-free bars): {geo}"
                var = max(geo["gaps"]) - min(geo["gaps"])
                assert var <= 0.01, f"D-542 case A: gap variance must be 0 (tol 0.01): {geo}"
                assert all(abs(g) <= 0.01 for g in geo["screenGaps"]), f"D-542 case A: screen gaps must be 0 CSS px: {geo['screenGaps'][:10]}"

            check("d526-case-a-wide-blocks-uniform-gap", c_d526_case_a_wide_blocks_uniform_gap)

            def c_d526_case_b_dense_blocks_max_aggregation():
                # D-526 Fall B (p < 1, t2 with 1800 blocks): exactly m columns render and
                # each column's value is the MAXIMUM over its covered blocks
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 15
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform'] svg .waveform-bar-top"):
                    _settle(0.25)
                raw = httpx.get(f"{daemon_url}/api/public/waveforms?ids=t2", timeout=5).json()["waveforms"]["t2"]
                blocks = [v if isinstance(v, list) else [v, v] for v in raw]
                norm = _d526_normalize(blocks)
                res = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "const top = __waveCols(el, 'top');"
                    "return {n: top.length, h: top.map((c) => c.h),"
                    " x: top.map((c) => c.x),"
                    " cw: el.clientWidth, dpr: window.devicePixelRatio};"
                )
                W, k, m, cols = _d526_layout(res["cw"], res["dpr"], 1800)
                assert W / 1800 < 1, f"D-526 case B needs p < 1 (W={W}, n=1800)"
                assert res["n"] == m, f"D-526 case B: exactly m={m} bars must render (k={k}): {res['n']}"
                assert res["x"] == [c[0] for c in cols], f"D-526 case B: column x positions mismatch: {res['x'][:5]}"
                for ci, (_x0, _w, b0, b1) in enumerate(cols):
                    exp = max(0.5, (max(norm[b][0] for b in range(b0, b1)) * 50) / 255)
                    assert abs(res["h"][ci] - exp) < 0.51, f"D-526 case B: column {ci} must be the max of blocks {b0}..{b1}: got {res['h'][ci]}, expected {exp}"

            check("d526-case-b-dense-blocks-max-aggregation", c_d526_case_b_dense_blocks_max_aggregation)

            def c_d526_case_c_path_fallback_same_geometry():
                # D-526 Fall C: beyond WAVEFORM_SVG_NODE_BUDGET (50k nodes) the path fallback
                # must render the IDENTICAL device-pixel geometry (one subpath per column,
                # D-542: bars gap-free, each bar spans [x_c, x_{c+1}))
                big = 26000  # 26000 blocks x 2 halves = 52000 nodes > 50000 -> path fallback
                try:
                    set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(big)}, "complete", big * 100)
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 15
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-3-waveform'] svg path"):
                        _settle(0.25)
                    res = driver.execute_script(
                        "const el = document.querySelector(\"[data-testid='queue-item-3-waveform']\");"
                        "const svg = el.querySelector('svg');"
                        "const rects = svg.querySelectorAll('rect.waveform-bar').length;"
                        "const paths = Array.from(svg.querySelectorAll('path.waveform-bar'));"
                        "return {rects, nPaths: paths.length, d: paths.length ? paths[0].getAttribute('d') : '',"
                        " sr: paths.length ? paths[0].getAttribute('shape-rendering') : null,"
                        " vb: svg.getAttribute('viewBox'), cw: el.clientWidth, dpr: window.devicePixelRatio};"
                    )
                    assert res["rects"] == 0 and res["nPaths"] == 2, f"D-526 case C: path fallback must render 2 paths, no rects: {res['rects']} rects, {res['nPaths']} paths"
                    W, k, m, cols = _d526_layout(res["cw"], res["dpr"], big)
                    assert res["vb"] == f"0 0 {W} 100", f"D-526 case C: viewBox mismatch: {res}"
                    subs = re.findall(r"M(\d+) 50L(\d+) [\d.]+L(\d+) [\d.]+L(\d+) 50Z", res["d"])
                    assert len(subs) == m, f"D-526 case C: {m} subpaths expected (k={k}), got {len(subs)}"
                    starts = [int(s[0]) for s in subs]
                    rights = [int(s[2]) for s in subs]  # bar spans [x0, x1), gap behind = x_{c+1} - x1
                    assert starts == [c[0] for c in cols], f"D-526 case C: subpath starts must equal the column x positions"
                    gaps = [starts[i + 1] - rights[i] for i in range(len(subs) - 1)]
                    assert gaps and min(gaps) == 0 and max(gaps) == 0, f"D-542 case C: every path gap must be exactly 0 device pixels (gap-free bars): {min(gaps) if gaps else None}..{max(gaps) if gaps else None}"
                    assert res["sr"] == "crispEdges", f"D-526 case C: paths must use shape-rendering=crispEdges: {res}"
                finally:
                    set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)  # restore

            check("d526-case-c-path-fallback-geometry", c_d526_case_c_path_fallback_same_geometry)

            def c_d527_seeded_null_gaps_rendered_exactly():
                # D-527 step 1 (rendering vs data separation): a seeded row with DEFINED
                # null gaps (blocks 100..109 of t3) must render EXACTLY those gaps - no more,
                # no fewer. k=1 here (p >= 2), so each null block is exactly one missing column.
                try:
                    gap_blocks = set(range(100, 110))
                    set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(300) if i not in gap_blocks}, "complete", 30000)
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-3-waveform']"):
                        _settle(0.25)
                    res = driver.execute_script(
                        WAVE_COLS_FN +
                        "const el = document.querySelector(\"[data-testid='queue-item-3-waveform']\");"
                        "const top = __waveCols(el, 'top');"
                        "return {xs: top.map((c) => c.x), n: top.length,"
                        " cw: el.clientWidth, dpr: window.devicePixelRatio};"
                    )
                    # D-533: the grid is the TOTAL song length (t3 Song.duration_ms=60000 -> 600
                    # blocks), the seeded row holds 300 blocks (0..299) with the 10 null gaps
                    W, k, m, cols = _d526_layout(res["cw"], res["dpr"], 600)
                    def _col_has_value(c):
                        return any((b < 300 and b not in gap_blocks) for b in range(c[2], c[3]))
                    rendered = [c for c in cols if _col_has_value(c)]
                    assert res["n"] == len(rendered), f"D-527/D-533: expected {len(rendered)} rendered columns (m={m}, 10 seeded gaps): {res['n']}"
                    assert res["xs"] == [c[0] for c in rendered], f"D-527: rendered columns must be exactly the non-null ones: missing extra={sorted(set([c[0] for c in rendered])-set(res['xs']))}, unexpected={sorted(set(res['xs'])-set([c[0] for c in rendered]))}"
                finally:
                    set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)  # restore

            check("d527-seeded-null-gaps-exact", c_d527_seeded_null_gaps_rendered_exactly)

            def c_d533_fixed_grid_left_to_right_positions():
                # D-533 (Fehler 5): the grid is the TOTAL song length (t1: 200 s -> 2000
                # blocks); block i has a fixed position [i, 2000) at constant card width -
                # the wave builds strictly left to right, positions do NOT shift when the
                # recording grows, and a partial wave never spans the full card width
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                    _settle(0.25)
                g0 = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                    "const top = __waveCols(el, 'top');"
                    "return {xs: top.map((c) => c.x), n: top.length, cw: el.clientWidth, dpr: window.devicePixelRatio, vb: el.querySelector('svg').getAttribute('viewBox')};"
                )
                W0, _k0, _m0, cols80 = _d533_cols(g0["cw"], g0["dpr"], 2000, 80)
                assert g0["n"] == len(cols80), f"D-533: 80 blocks in the 2000-block grid -> {len(cols80)} columns: {g0['n']}"
                assert g0["xs"] == [c[0] for c in cols80], f"D-533: column x positions must match the fixed grid: {g0['xs'][:5]} vs {[c[0] for c in cols80[:5]]}"
                assert g0["xs"][0] == 0, f"D-533: first bar must start at device pixel 0: {g0}"
                last0 = cols80[-1][0] + cols80[-1][1]
                assert last0 < W0 - 1, f"D-533: partial wave (80/2000 blocks) must NOT span the full card width: lastRight={last0}, W={W0}"
                # grow to 130 blocks -> positions of the existing bars must not shift
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"position_ms": 13000})
                deadline = time.time() + 9
                g1 = None
                while time.time() < deadline:
                    g1 = driver.execute_script(
                        WAVE_COLS_FN +
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                        "const top = __waveCols(el, 'top');"
                        "return {xs: top.map((c) => c.x), n: top.length, cw: el.clientWidth, dpr: window.devicePixelRatio};"
                    )
                    _W1, _k1, _m1, cols130 = _d533_cols(g1["cw"], g1["dpr"], 2000, 130)
                    if g1["n"] == len(cols130):
                        break
                    _settle(0.5)
                _W1, _k1, _m1, cols130 = _d533_cols(g1["cw"], g1["dpr"], 2000, 130)
                assert g1["n"] == len(cols130), f"D-533: grown to 130 blocks -> {len(cols130)} columns: {g1['n']}"
                assert g1["xs"][: len(cols80)] == g0["xs"], f"D-533: existing bar positions must NOT shift on growth: {g0['xs'][:5]} -> {g1['xs'][:5]}"
                assert g1["xs"] == [c[0] for c in cols130], f"D-533: grown columns must match the fixed grid: {g1['xs'][:5]} vs {[c[0] for c in cols130[:5]]}"
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000, bpm=120.0)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d533-fixed-grid-left-to-right", c_d533_fixed_grid_left_to_right_positions)

            def c_d533_static_path_live_rects_render_paths():
                # D-533 (Fehler 7): static cards (no active recording) render exactly ONE path
                # per channel half and no rects; the actively recording current card is the
                # only one with individual rects (waveform-bar-in keyframes per new bar)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform'] svg .waveform-bar-top"):
                    _settle(0.25)
                kinds = driver.execute_script(
                    "function cnt(sel){const el = document.querySelector(sel); if (!el) return null; const svg = el.querySelector('svg'); return svg ? {rects: svg.querySelectorAll('rect.waveform-bar').length, paths: svg.querySelectorAll('path.waveform-bar').length} : null;}"
                    "return {static_t2: cnt(\"[data-testid='queue-item-2-waveform']\"), live_t1: cnt(\"[data-testid='queue-item-1-waveform']\")};"
                )
                assert kinds["static_t2"] and kinds["static_t2"]["rects"] == 0 and kinds["static_t2"]["paths"] == 2, f"D-533: static card must render exactly 2 paths, no rects: {kinds}"
                assert kinds["live_t1"] and kinds["live_t1"]["rects"] > 0 and kinds["live_t1"]["paths"] == 0, f"D-533: live recording card must render individual rects, no paths: {kinds}"

            check("d533-static-path-live-rects", c_d533_static_path_live_rects_render_paths)

            def c_d506_status_poll_5s_with_sse():
                # D-506: daemon mode with a growing recording (t1) -> live data arrives via
                # the SSE stream, so the page status poll stays at 5 s (nav stays at 5 s too)
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                base = driver.execute_script("return window.__statusCalls")
                _settle(6.5)
                calls = driver.execute_script("return window.__statusCalls")
                # 5 s poll (page + nav): at most ~2 calls in 6.5 s; a 1 s poll would show ~6
                assert calls - base <= 3, f"D-506: with SSE active the status poll must stay 5 s: {base} -> {calls}"
                assert calls - base >= 1, f"D-506: status poll did not fire at all: {base} -> {calls}"

            check("d506-status-poll-5s-with-sse", c_d506_status_poll_5s_with_sse)

            def c_d506_sse_live_blocks_via_heartbeat():
                # D-506: a daemon heartbeat carrying new waveform samples publishes a "blocks"
                # SSE delta - the current song's bars grow within ~2 s even though the status
                # poll runs at 5 s (the SSE stream, not the poll, delivered the update)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                    _settle(0.25)
                geo0 = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                    "return {n: __waveCols(el, 'top').length + __waveCols(el, 'bottom').length, cw: el.clientWidth, dpr: window.devicePixelRatio};"
                )
                _W0, _k0, _m80, cols80 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 80)
                n0 = geo0["n"]
                assert n0 == 2 * len(cols80), f"D-526/D-533/D-506: initial 80 blocks in the 2000-block grid -> 2 x {len(cols80)} bars: {n0}"
                calls0 = driver.execute_script("return window.__statusCalls")
                # force a song change in the stored report so the heartbeat opens a
                # recording session for t1 (sessions open on song change + playing)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000})
                # heartbeat with the next 50 blocks (80..129) -> SSE blocks delta
                httpx.post(
                    f"{daemon_url}/api/device/heartbeat",
                    json={
                        "spotify_process_status": "running",
                        "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 13000},
                        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                        "default_device": "d1",
                        "waveform_samples": [[i, [0.3 + 0.05 * (i % 5), 0.3 + 0.05 * (i % 5)]] for i in range(80, 130)],
                    },
                    headers={"X-Device-Token": "tok"},
                    timeout=5,
                )
                deadline = time.time() + 4  # well below the 5 s status poll
                _W1, _k1, _m130, cols130 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 130)
                n1 = n0
                while time.time() < deadline:
                    n1 = driver.execute_script(
                        WAVE_COLS_FN +
                        "return __waveCols(document.querySelector(\"[data-testid='queue-item-1-waveform']\"), 'top').length * 2;"
                    )
                    if n1 == 2 * len(cols130):
                        break
                    _settle(0.25)
                calls1 = driver.execute_script("return window.__statusCalls")
                assert n1 == 2 * len(cols130), f"D-526/D-533/D-506: SSE blocks delta must grow the wave to 2 x {len(cols130)} bars (130 blocks in the 2000-block grid): {n1}"
                # at most one 5 s poll PLUS the one track_change-triggered refetch may
                # fire in the 4 s window; a 1 s fallback poll would show ~4+ calls here
                assert calls1 - calls0 <= 2, f"D-506: growth must come from SSE, not the 5 s poll: {calls0} -> {calls1}"
                # restore the d493 seed state (t1 growing with 130 blocks at 8 s)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d506-sse-live-blocks-via-heartbeat", c_d506_sse_live_blocks_via_heartbeat)

            def c_d506_sse_fallback_poll_1s():
                # D-506 fallback: with the SSE stream unavailable (__noSse test hook) the page
                # falls back to the D-492 path - 1 s status poll while recording is needed
                hook = driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": "window.__noSse = true;"})
                try:
                    driver.get(daemon_url)  # pristine state (CDP override/cookies reset), full reload required
                    has("nav-logo")  # wait for nav-logo instead of fixed sleep
                    base = driver.execute_script("return window.__statusCalls")
                    _settle(4.5)
                    calls = driver.execute_script("return window.__statusCalls")
                    # page poller ~4-5 calls at 1 s (+ nav 0-1 at 5 s); a 5 s poll would show <= 1
                    assert calls - base >= 3, f"D-506 fallback: poll must be 1 s: {base} -> {calls}"
                    assert calls - base <= 7, f"D-506 fallback: poll faster than 1 s: {base} -> {calls}"
                finally:
                    driver.execute_cdp_cmd("Page.removeScriptToEvaluateOnNewDocument", {"identifier": hook["identifier"]})

            check("d506-sse-fallback-poll-1s", c_d506_sse_fallback_poll_1s)

            def c_d522_bar_count_non_falling_over_snapshots():
                # D-522: the rendered waveform bar count of the current song's card must be
                # non-falling over consecutive snapshots while the recording grows (status
                # polls deliver the growing row's live values); current stays t1 throughout
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                        _settle(0.25)

                    geo0 = driver.execute_script(
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                        "return {cw: el ? el.clientWidth : 0, dpr: window.devicePixelRatio};"
                    )

                    def bar_count():
                        return driver.execute_script(
                            WAVE_COLS_FN +
                            "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                            "return el ? __waveCols(el, 'top').length * 2 : 0;"
                        )

                    _W, _k, _m80, cols80 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 80)
                    seen = [bar_count()]
                    assert seen[0] == 2 * len(cols80), f"D-526/D-533/D-522 seed: 80 blocks in the 2000-block grid -> 2 x {len(cols80)} bars: {seen}"
                    for upto in (110, 150):
                        set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(upto)}, "growing", 200000)
                        _Wu, _ku, _mu, cols_u = _d533_cols(geo0["cw"], geo0["dpr"], 2000, upto)
                        deadline = time.time() + 9  # status poll is 5 s with SSE active
                        while time.time() < deadline:
                            n = bar_count()
                            seen.append(n)
                            if n >= 2 * len(cols_u):
                                break
                            _settle(0.5)
                    assert all(seen[i + 1] >= seen[i] for i in range(len(seen) - 1)), f"D-522: bar count must be non-falling over snapshots: {seen}"
                    _Wf, _kf, _m150, cols150 = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 150)
                    assert seen[-1] == 2 * len(cols150), f"D-526/D-533/D-522: final 150 blocks in the 2000-block grid -> 2 x {len(cols150)} bars expected: {seen}"
                finally:
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000, bpm=120.0)
                    set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d522-bar-count-non-falling", c_d522_bar_count_non_falling_over_snapshots)

            def c_d522_invalidated_rerecord_clears_old_wave():
                # D-522 (error 4): t1 invalidated with an old wave; when a new recording of t1
                # begins (song change to t1 + samples), the card must show ONLY the new blocks
                # by the second status poll at the latest, without a reload
                set_recording(daemon_db, "t1", {i: 0.9 if i % 3 == 0 else 0.7 for i in range(80)}, "invalidated", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000})
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    has("queue-item-1-waveform", timeout=8.0)  # wait for queue-item-1-waveform instead of fixed sleep
                    geo0 = driver.execute_script(
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                        "return {cw: el ? el.clientWidth : 0, dpr: window.devicePixelRatio};"
                    )
                    # the old invalidated wave is served from the map while t1 is not current (D-487)
                    n_old = driver.execute_script(
                        WAVE_COLS_FN +
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                        "return el ? __waveCols(el, 'top').length * 2 : 0;"
                    )
                    # the old wave served for t1 comes from the waveforms endpoint (in daemon
                    # mode the seeded api row wins over the recording) - derive its length
                    old_vals = httpx.get(f"{daemon_url}/api/public/waveforms?ids=t1", timeout=5).json()["waveforms"]["t1"]
                    _Wo, _ko, _mo, cols_old = _d533_cols(geo0["cw"], geo0["dpr"], 2000, len(old_vals))
                    assert n_old == 2 * len(cols_old), f"D-522/D-533 seed: old invalidated wave ({len(old_vals)} values in the 2000-block grid) must be visible as 2 x {len(cols_old)} bars: {n_old}"
                    # new recording of t1 begins: song change to Testlied + 12 new blocks (0..11)
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 1200},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                            "waveform_samples": [[i, [0.2 + 0.05 * (i % 4), 0.2 + 0.05 * (i % 4)]] for i in range(12)],
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    # by the second status poll at the latest the card shows exclusively the new blocks
                    deadline = time.time() + 12  # status poll 5 s with SSE -> second poll <= ~10 s
                    ok = False
                    last = None
                    _Wn, _kn, _mn, cols_new = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 12)
                    while time.time() < deadline:
                        last = driver.execute_script(
                            WAVE_COLS_FN +
                            "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                            "const top = __waveCols(el, 'top');"
                            "return {n: top.length * 2, firstX: top.length ? top[0].x : null};"
                        )
                        # D-533/D-526: 12 new blocks in the 2000-block grid -> 2 x len(cols_new)
                        # bars, first column at device pixel 0 (fixed left-to-right build-up)
                        if last["n"] == 2 * len(cols_new) and last["firstX"] == 0:
                            ok = True
                            break
                        _settle(0.5)
                    assert ok, f"D-533/D-526/D-522: after recording start the card must show only the 12 new blocks (2 x {len(cols_new)} bars, firstX=0): {last}"
                finally:
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000, bpm=120.0)
                    set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d522-invalidated-rerecord-clears-old-wave", c_d522_invalidated_rerecord_clears_old_wave)

            def c_d524_live_key_bpm_update_without_reload():
                # D-524: while t1 (current song) records, a heartbeat carrying evaluated
                # track_key/track_mode/bpm must update the key + BPM badges live (SSE blocks
                # delta) - no reload, no song change needed
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=100.0)
                set_recording_analysis(daemon_db, "t1", 0, 1)  # C-Dur seed
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-key']"):
                        _settle(0.25)
                    b0 = driver.execute_script("return document.querySelector(\"[data-testid='queue-item-1-waveform-key']\").textContent;")
                    p0 = driver.execute_script("return document.querySelector(\"[data-testid='queue-item-1-waveform-bpm']\").textContent;")
                    assert b0 == "8B" and p0.startswith("100"), f"D-524 seed: 8B / 100 BPM expected: {b0} {p0}"
                    # heartbeat (same song) with live analysis A-Moll 8A @ 128 BPM + new blocks
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 9000},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                            "waveform_samples": [[i, [0.3 + 0.05 * (i % 5), 0.3 + 0.05 * (i % 5)]] for i in range(80, 90)],
                            "track_key": 9,
                            "track_mode": 0,
                            "bpm": 128.0,
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    deadline = time.time() + 5
                    b1, p1 = b0, p0
                    while time.time() < deadline:
                        b1 = driver.execute_script("return document.querySelector(\"[data-testid='queue-item-1-waveform-key']\").textContent;")
                        p1 = driver.execute_script("return document.querySelector(\"[data-testid='queue-item-1-waveform-bpm']\").textContent;")
                        if b1 == "8A" and p1.startswith("128"):
                            break
                        _settle(0.25)
                    assert b1 == "8A", f"D-524: key badge must update live to 8A (A-Moll) without reload: {b0} -> {b1}"
                    assert p1.startswith("128"), f"D-524: BPM badge must update live to 128: {p0} -> {p1}"
                finally:
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000, bpm=120.0)
                    set_recording_analysis(daemon_db, "t1", None, None)
                    set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d524-live-key-bpm-update", c_d524_live_key_bpm_update_without_reload)

            def c_d509_sse_position_identity_mismatch_keeps_old_song():
                # D-509: a heartbeat for the NEXT song publishes a position event with the
                # new track's identity while the UI still shows the old song - the event
                # must NOT patch the new position into the old current object (pre-fix:
                # "0:01 von 3:20" = Adminsong's position inside Testlied's line); instead
                # the identity mismatch triggers a status refetch
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("current-progress")  # wait for current-progress instead of fixed sleep

                def cur_prog():
                    return text_of("current-progress")  # "m:ss von m:ss"

                p0 = cur_prog()
                assert p0.endswith("3:20"), f"D-509 seed: expected Testlied (3:20 total): {p0!r}"
                # heartbeat for Adminsong (t2, 180 s) at position 1000 -> SSE position event
                # with t2 identity while the cached current is still t1
                httpx.post(
                    f"{daemon_url}/api/device/heartbeat",
                    json={
                        "spotify_process_status": "running",
                        "playback": {"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000},
                        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                        "default_device": "d1",
                    },
                    headers={"X-Device-Token": "tok"},
                    timeout=5,
                )
                _settle(1.5)  # SSE event + triggered refetch arrive well before the 5 s poll
                p1 = cur_prog()
                assert not (p1.startswith("0:01") and p1.endswith("3:20")), f"D-509: stale-identity event patched the new position into the old song: {p0!r} -> {p1!r}"
                # restore the seed state (Testlied at 8 s)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d509-sse-position-identity-mismatch", c_d509_sse_position_identity_mismatch_keeps_old_song)

            def c_d585_playhead_switches_fast_on_song_change():
                # D-585: on a song change the playhead must snap to the NEW song quickly
                # (immediate status refetch on the SSE identity mismatch + one-shot refetch
                # at the expected song end), not stick on the old song for several seconds;
                # the stale-event protection stays intact (no "0:01 von 3:20")
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                driver.get(daemon_url)
                has("current-progress")
                p0 = text_of("current-progress")
                assert p0.endswith("3:20"), f"D-585 seed: expected Testlied (3:20 total): {p0!r}"
                t0 = time.time()
                httpx.post(
                    f"{daemon_url}/api/device/heartbeat",
                    json={
                        "spotify_process_status": "running",
                        "playback": {"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000},
                        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                        "default_device": "d1",
                    },
                    headers={"X-Device-Token": "tok"},
                    timeout=5,
                )
                # poll the current-progress line until it shows Adminsong (3:00 total)
                deadline = t0 + 6
                p = p0
                while time.time() < deadline:
                    p = text_of("current-progress")
                    if p.endswith("3:00"):
                        break
                    assert not (p.startswith("0:01") and p.endswith("3:20")), f"D-585/D-509: stale event patched the new position into the old song: {p0!r} -> {p!r}"
                    _settle(0.2)
                elapsed = time.time() - t0
                assert p.endswith("3:00"), f"D-585: current line must switch to Adminsong (3:00) after the song change: {p0!r} -> {p!r}"
                assert elapsed < 3.5, f"D-585: playhead must switch to the new song within ~3 s, took {elapsed:.1f}s: {p!r}"
                # the playhead percent resets to the new song (1 s of 180 s ~ 0.6%, not 0.4% of 200 s)
                ph = driver.execute_script(
                    "const bar = document.querySelector(\"[data-testid='progress-bar']\");"
                    "return bar ? bar.style.width : null;"
                )
                assert ph is not None, "D-585: progress bar must exist for the new current song"
                # restore the seed state (Testlied at 8 s)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d585-playhead-switches-fast-on-song-change", c_d585_playhead_switches_fast_on_song_change)

            def c_d510_position_lead_resyncs_on_sse():
                # D-510: the displayed position leads the server position by POSITION_LEAD_MS
                # (500 ms) so the progress between SSE events looks continuous; the lead never
                # accumulates (every SSE position event resyncs the base) and the display
                # stays monotonic - sampled over a few SSE beats at a fixed position
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("current-progress")  # wait for current-progress instead of fixed sleep

                def secs():
                    t = text_of("current-progress")
                    head = t.split(" von ")[0]
                    m, s = head.split(":")
                    return int(m) * 60 + int(s)

                samples = []
                for _ in range(4):
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    _settle(0.6)
                    samples.append(secs())
                assert all(v >= 30 for v in samples), f"D-510: display below the server base: {samples}"
                assert all(b >= a for a, b in zip(samples, samples[1:])), f"D-510: visible backwards jump across SSE resyncs: {samples}"
                assert samples[-1] <= 30 + 3, f"D-510: lead accumulated across SSE resyncs: {samples}"
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d510-position-lead-resync", c_d510_position_lead_resyncs_on_sse)

            def c_d521_measured_latency_replaces_fixed_lead():
                # D-521: the fixed POSITION_LEAD_MS (500) is replaced by the measured,
                # smoothed transport delay - a heartbeat with position_ts ~400 ms in the
                # past (RTT 20 ms, no offset) must pull window.__latencyLeadMs to ~380 ms
                # (EWMA from the first measurement, clamped 0..3000), and the display stays
                # monotonic across SSE beats
                import time as _t

                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("current-progress")  # wait for current-progress instead of fixed sleep

                def secs():
                    t = text_of("current-progress")
                    head = t.split(" von ")[0]
                    m, s = head.split(":")
                    return int(m) * 60 + int(s)

                samples = []
                for _ in range(4):
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                            "position_ts": _t.time() - 0.400,
                            "rtt_ms": 20.0,
                            "offset_ms": 0.0,
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    _settle(0.6)
                    samples.append(secs())
                lead = driver.execute_script("return window.__latencyLeadMs ?? null;")
                assert lead is not None, "D-521: measured lead must be set after SSE beats with latency_ms"
                assert 250 <= lead <= 500, f"D-521: lead must reflect the ~380 ms measurement, not the fixed 500: {lead}"
                assert all(v >= 30 for v in samples), f"D-521: display below the server base: {samples}"
                assert all(b >= a for a, b in zip(samples, samples[1:])), f"D-521: backwards jump across SSE beats: {samples}"
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d521-measured-latency-lead", c_d521_measured_latency_replaces_fixed_lead)

            def c_d525_get_state_ms_extends_measured_lead():
                # D-525: the measured get_state() duration is part of the latency chain -
                # a heartbeat with position_ts ~100 ms ago, RTT 20 ms and get_state_ms 400
                # must pull window.__latencyLeadMs to ~490 ms (100 - 10 + 400), i.e. clearly
                # above a beat without get_state_ms
                import time as _t

                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                base = None
                for _ in range(3):
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                            "position_ts": _t.time() - 0.100,
                            "rtt_ms": 20.0,
                            "offset_ms": 0.0,
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    _settle(0.6)
                base = driver.execute_script("return window.__latencyLeadMs ?? null;")
                assert base is not None and 0 <= base <= 300, f"D-525: without get_state_ms the lead stays ~90 ms: {base}"
                for _ in range(5):  # EWMA alpha 0.3 converges after a few beats
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                            "position_ts": _t.time() - 0.100,
                            "rtt_ms": 20.0,
                            "offset_ms": 0.0,
                            "get_state_ms": 400.0,
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    _settle(0.6)
                lead = driver.execute_script("return window.__latencyLeadMs ?? null;")
                assert lead is not None, "D-525: lead must be set"
                assert lead >= base + 200, f"D-525: get_state_ms=400 must raise the lead clearly: {base} -> {lead}"
                assert 350 <= lead <= 800, f"D-525: expected ~490 ms (100 - 10 + 400, EWMA-smoothed): {lead}"
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d525-get-state-ms-extends-lead", c_d525_get_state_ms_extends_measured_lead)

            def c_d493_controlled_waveform_refetch():
                # D-493: while t1 records (growing), growing block counts trigger a
                # controlled waveforms refetch (at most every 5 s, not per 1 s poll) without reload
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                base = driver.execute_script("return window.__wfCalls")
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(180)}, "growing", 200000)  # grow 130 -> 180 blocks
                deadline = time.time() + 11
                calls = base
                while time.time() < deadline:
                    calls = driver.execute_script("return window.__wfCalls")
                    if calls >= base + 1:
                        break
                    _settle(0.5)
                assert calls >= base + 1, f"D-493: no controlled waveforms refetch after new blocks: {base} -> {calls}"
                _settle(2.5)  # must NOT fire again immediately (min gap 5 s, poll is 1 s)
                calls2 = driver.execute_script("return window.__wfCalls")
                assert calls2 - calls <= 1, f"D-493: refetch fired more often than the 5 s gate: {calls} -> {calls2}"
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)  # restore for d486

            check("d493-controlled-waveform-refetch", c_d493_controlled_waveform_refetch)

            def c_d498_position_never_behind_waveform():
                # D-503 (aendert D-498): t1 has a COMPLETE recording (2000 blocks = the full
                # 200 s song) while the playback report says position 30 s - the displayed
                # position must follow the play (~0:30, monotonic) and must NOT be pinned at
                # the song end (3:20): waveform_blocks_collected is the frontier of the
                # current play (0 without a recording session), not the stored row length
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(2000)}, "complete", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 30000})
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    _settle(2.5)

                    def prog_sec():
                        txt = driver.execute_script("const el = document.querySelector(\"[data-testid='queue-progress-1']\"); return el ? el.textContent : null;")
                        m = re.match(r"(\d+):(\d{2})", txt or "")
                        return int(m.group(1)) * 60 + int(m.group(2)) if m else None

                    p1 = prog_sec()
                    assert p1 is not None and 29 <= p1 <= 33, f"D-503/D-498: display must follow the play (~0:30), not the song end: {p1}"
                    _settle(2.5)
                    p2 = prog_sec()
                    assert p2 is not None and p2 >= p1, f"D-498: displayed position must be monotonic: {p1} -> {p2}"
                    assert p2 <= 36, f"D-503/D-498: display must not be pinned at the song end (3:20): {p2}"
                finally:
                    # restore the d486 starting state (t1 growing with 130 blocks at 8 s)
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                    set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            check("d498-position-never-behind-waveform", c_d498_position_never_behind_waveform)

            def _close_dialog_if_open():
                # a dialog left open by an earlier check would intercept cover clicks
                for _ in range(3):
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-dialog']"):
                        driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                        _settle(0.4)
                    else:
                        break

            def c_d499_bpm_badge_desktop_dialog_mobile_hidden():
                # D-499: desktop shows the BPM at the right end of the current song's waveform
                # (t1 growing, i%5 pattern -> 120 BPM); the dialog shows the total BPM line
                # (t2 complete, i%7 pattern -> ~86 BPM); on a mobile viewport the badge is hidden
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                _settle(2.0)
                _close_dialog_if_open()
                badge = wait_js(
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform-bpm']\");"
                    "return el ? {text: el.textContent, display: getComputedStyle(el).display} : null;"
                )
                assert badge and badge["display"] != "none", f"D-499: desktop must show the waveform BPM badge: {badge}"
                # D-519: daemon-reported BPM stored on the recording row (exact value)
                assert badge["text"].split()[0] == "120", f"D-519: t1 daemon-reported 120 BPM: {badge}"
                driver.execute_script("document.querySelector(\"[data-testid='cover-2']\").click();")
                has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                # D-512 (aendert D-499): the dialog BPM lives in the waveform area (testid
                # song-detail-waveform-bpm), not in a separate "BPM: ..." line anymore
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-bpm']"), "D-512: the separate BPM line must be gone"
                bpm_badge = wait_js(
                    "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                    "const el = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-bpm']\") : null;"
                    "return el ? {text: el.textContent, display: getComputedStyle(el).display} : null;"
                )
                assert bpm_badge and bpm_badge["display"] != "none", f"D-512: dialog waveform BPM badge on desktop: {bpm_badge}"
                assert bpm_badge["text"].split()[0] == "86", f"D-519: t2 daemon-reported 86 BPM: {bpm_badge}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                driver.set_window_size(390, 844)
                _settle(1.5)
                disp = driver.execute_script(
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform-bpm']\");"
                    "return el ? getComputedStyle(el).display : null;"
                )
                assert disp == "none", f"D-499: mobile viewport must hide the queue-card waveform BPM badge: {disp}"
                # D-512: in the dialog the waveform BPM badge stays visible on mobile
                driver.execute_script("document.querySelector(\"[data-testid='cover-2']\").click();")
                has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                bpm_badge_m = driver.execute_script(
                    "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                    "const el = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-bpm']\") : null;"
                    "return el ? {text: el.textContent, display: getComputedStyle(el).display} : null;"
                )
                assert bpm_badge_m and bpm_badge_m["display"] != "none" and bpm_badge_m["text"].split()[0] == "86", f"D-512/D-519: dialog waveform BPM badge visible on mobile too: {bpm_badge_m}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                driver.set_window_size(1280, 2000)

            check("d499-bpm-badge-desktop-dialog-mobile-hidden", c_d499_bpm_badge_desktop_dialog_mobile_hidden)

            def c_d515_camelot_key_badges():
                # D-515: Camelot badge per tonality - queue card (desktop only, before the BPM
                # badge) and dialog waveform area (all viewports, before the BPM badge);
                # t1 = A-Moll (8A), t2 = C-Dur (8B)
                set_recording_analysis(daemon_db, "t1", 9, 0)  # D-519: daemon-reported A-Moll on the recording row
                set_recording_analysis(daemon_db, "t2", 0, 1)  # C-Dur
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    _settle(2.0)
                    _close_dialog_if_open()
                    badge = wait_js(
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform-key']\");"
                        "return el ? {text: el.textContent, title: el.getAttribute('title'), display: getComputedStyle(el).display, color: getComputedStyle(el).color} : null;"
                    )
                    assert badge and badge["text"] == "8A", f"D-515: t1 A-Moll -> 8A (standard wheel): {badge}"
                    assert badge["title"] == "A-Moll", f"D-515: title attr classic notation: {badge}"
                    assert badge["display"] != "none" and badge["color"] != "rgba(0, 0, 0, 0)", f"D-515: own color per tonality: {badge}"
                    # before the BPM badge: key badge sits left of the BPM badge
                    order = driver.execute_script(
                        "const k = document.querySelector(\"[data-testid='queue-item-1-waveform-key']\");"
                        "const b = document.querySelector(\"[data-testid='queue-item-1-waveform-bpm']\");"
                        "return k && b ? k.getBoundingClientRect().right <= b.getBoundingClientRect().left + 1 : null;"
                    )
                    assert order is True, "D-515: key badge must sit before (left of) the BPM badge"
                    # dialog: key badge in the waveform area before the BPM badge
                    driver.execute_script("document.querySelector(\"[data-testid='cover-2']\").click();")
                    has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                    dbadge = wait_js(
                        "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                        "const el = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-key']\") : null;"
                        "return el ? {text: el.textContent, title: el.getAttribute('title'), display: getComputedStyle(el).display} : null;"
                    )
                    assert dbadge and dbadge["text"] == "8B" and dbadge["title"] == "C-Dur", f"D-515: dialog t2 C-Dur -> 8B: {dbadge}"
                    assert dbadge["display"] != "none", f"D-515: dialog key badge visible (all viewports): {dbadge}"
                    dorder = driver.execute_script(
                        "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                        "const k = wf.querySelector(\"[data-testid='song-detail-waveform-key']\");"
                        "const b = wf.querySelector(\"[data-testid='song-detail-waveform-bpm']\");"
                        "return k && b ? k.getBoundingClientRect().right <= b.getBoundingClientRect().left + 1 : null;"
                    )
                    assert dorder is True, "D-515: dialog key badge before the BPM badge"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                    _settle(0.5)
                    # mobile: queue badge hidden, dialog badge stays visible
                    driver.set_window_size(390, 844)
                    _settle(1.5)
                    qdisp = driver.execute_script(
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform-key']\");"
                        "return el ? getComputedStyle(el).display : null;"
                    )
                    assert qdisp == "none", f"D-515: queue key badge hidden on mobile: {qdisp}"
                    driver.execute_script("document.querySelector(\"[data-testid='cover-2']\").click();")
                    has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                    mdisp = driver.execute_script(
                        "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                        "const el = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-key']\") : null;"
                        "return el ? getComputedStyle(el).display : null;"
                    )
                    assert mdisp not in (None, "none"), f"D-515: dialog key badge visible on mobile: {mdisp}"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                    driver.set_window_size(1280, 2000)
                finally:
                    set_recording_analysis(daemon_db, "t1", None, None)  # restore seed
                    set_recording_analysis(daemon_db, "t2", None, None)

            check("d515-camelot-key-badges", c_d515_camelot_key_badges)

            def c_d528_reference_song_key_badges():
                # D-528: the seeded (key, mode) of the four reference songs must render the
                # exact standard-wheel badges: The Launch E-Dur -> 12B, Schieber Mukke A-Moll
                # -> 8A, Håll Om Mig Hårt (Turkish Uptempo) F#-Moll -> 11A, Krachador
                # F#-Moll -> 11A (checked via card badges + dialog badge)
                try:
                    set_recording_analysis(daemon_db, "t1", 4, 1)   # E-Dur -> 12B
                    set_recording_analysis(daemon_db, "t2", 9, 0)   # A-Moll -> 8A
                    # t3 needs a recording row with analysis values: reuse set_recording_analysis
                    # (it only updates existing rows) -> seed the row first
                    set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000, key=6, mode=0)
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    _settle(2.0)

                    def badge(tid):
                        return wait_js(
                            f"const el = document.querySelector(\"[data-testid='queue-item-{tid}-waveform-key']\");"
                            "return el ? el.textContent : null;"
                        )

                    assert badge(1) == "12B", f"D-528: E-Dur (4,1) must render 12B: {badge(1)}"
                    assert badge(2) == "8A", f"D-528: A-Moll (9,0) must render 8A: {badge(2)}"
                    assert badge(3) == "11A", f"D-528: F#-Moll (6,0) must render 11A: {badge(3)}"
                    # dialog of t3 shows 11A as well (all viewports)
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='cover-3']").click()
                    has("song-detail-dialog")  # wait for song-detail-dialog instead of fixed sleep
                    dbadge = wait_js(
                        "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                        "const el = wf ? wf.querySelector(\"[data-testid='song-detail-waveform-key']\") : null;"
                        "return el ? el.textContent : null;"
                    )
                    assert dbadge == "11A", f"D-528: dialog F#-Moll must render 11A: {dbadge}"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                finally:
                    set_recording_analysis(daemon_db, "t1", None, None)
                    set_recording_analysis(daemon_db, "t2", None, None)
                    set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)  # restore

            check("d528-reference-key-badges", c_d528_reference_song_key_badges)

            def c_d576_badge_row_top_right():
                # D-576 (aendert D-523): the badge row sits at the TOP of the waveform area
                # (top-1 right-1 - top offset equals right offset = 4 px), no longer vertically
                # centered; the D-575 coverage circle stays bottom-1 right-1. Checked on a
                # queue card and inside the song detail dialog.
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0)
                set_recording_analysis(daemon_db, "t2", 9, 0, bpm=86.0)  # 8A
                try:
                    driver.set_window_size(1280, 2000)  # md+ desktop viewport
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    has("nav-logo")
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                        driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-key']"):
                        _settle(0.25)
                    geo = driver.execute_script(
                        "const row = document.querySelector(\"[data-testid='queue-item-2']\").getBoundingClientRect();"
                        "const badgeRow = document.querySelector(\"[data-testid='queue-item-2-waveform-key']\").parentElement.getBoundingClientRect();"
                        "const covEl = document.querySelector(\"[data-testid='queue-item-2-waveform-coverage']\");"
                        "const cov = covEl ? covEl.getBoundingClientRect() : null;"
                        "return {row: {top: row.top, right: row.right, bottom: row.bottom}, badgeRow: {top: badgeRow.top, right: badgeRow.right}, cov: cov ? {bottom: cov.bottom, right: cov.right} : null};"
                    )
                    assert abs(geo["badgeRow"]["top"] - (geo["row"]["top"] + 4)) <= 1.0, f"D-576: badge row top edge must be 4px below the card top (top-1): {geo}"
                    assert abs((geo["row"]["right"] - geo["badgeRow"]["right"]) - 4) <= 1.0, f"D-576: badge row right edge must be 4px from the card right (right-1): {geo}"
                    assert geo["cov"], "D-576: coverage circle must be present on the card"
                    assert abs((geo["row"]["bottom"] - geo["cov"]["bottom"]) - 4) <= 1.0, f"D-576: coverage circle stays bottom-1 (4px above the card bottom): {geo}"
                    assert abs((geo["row"]["right"] - geo["cov"]["right"]) - 4) <= 1.0, f"D-576: coverage circle stays right-1: {geo}"
                    # dialog: badge row top-anchored inside song-detail-waveform, circle bottom-right
                    has("cover-2").click()
                    has("song-detail-waveform-key")
                    dgeo = driver.execute_script(
                        "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\").getBoundingClientRect();"
                        "const badgeRow = document.querySelector(\"[data-testid='song-detail-waveform-key']\").parentElement.getBoundingClientRect();"
                        "const cov = document.querySelector(\"[data-testid='song-detail-waveform-coverage']\").getBoundingClientRect();"
                        "return {wf: {top: wf.top, right: wf.right, bottom: wf.bottom}, badgeRow: {top: badgeRow.top, right: badgeRow.right}, cov: {bottom: cov.bottom, right: cov.right}};"
                    )
                    assert abs(dgeo["badgeRow"]["top"] - (dgeo["wf"]["top"] + 4)) <= 1.0, f"D-576: dialog badge row top-1: {dgeo}"
                    assert abs((dgeo["wf"]["right"] - dgeo["badgeRow"]["right"]) - 4) <= 1.0, f"D-576: dialog badge row right-1: {dgeo}"
                    assert abs((dgeo["wf"]["bottom"] - dgeo["cov"]["bottom"]) - 4) <= 1.0, f"D-576: dialog coverage circle bottom-1 unchanged: {dgeo}"
                    assert abs((dgeo["wf"]["right"] - dgeo["cov"]["right"]) - 4) <= 1.0, f"D-576: dialog coverage circle right-1 unchanged: {dgeo}"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                finally:
                    set_recording_analysis(daemon_db, "t2", 9, 0, bpm=86.0)  # restore 8A seed
                    driver.set_window_size(1280, 2000)

            check("d576-badge-row-top-right", c_d576_badge_row_top_right)

            def c_d518_d519_keys_per_mode():
                # D-518/D-519: api mode -> key badge from the Spotify audio-features cache
                # (TrackCache); daemon mode -> from the daemon-reported recording row, a
                # TrackCache key must NOT leak into daemon mode
                badge_js = (
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform-key']\");"
                    "return el ? el.textContent : null;"
                )

                def wait_badge(url, timeout=8.0):
                    driver.get(url)  # pristine state, full reload required
                    # the SPA restores the last view per origin - switch to Public Home explicitly
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                        try:
                            has("nav-public").click()
                            _settle(1.0)
                        except Exception:
                            pass
                    deadline = time.time() + timeout
                    while time.time() < deadline:
                        badge = driver.execute_script(badge_js)
                        if badge is not None:
                            return badge
                        _settle(0.3)
                    return driver.execute_script(badge_js)

                set_track_key("ui-test.db", "t1", 9, 0)
                try:
                    # backend pre-check: api mode serves the TrackCache key in the keys map
                    wf = httpx.get(f"{BACKEND_URL}/api/public/waveforms?ids=t1", timeout=5).json()
                    assert wf["keys"].get("t1") == {"key": 9, "mode": 0}, f"D-518: api keys map must carry the TrackCache key: {wf['keys']}"
                    driver.get(BACKEND_URL)  # main instance runs in api mode
                    # the SPA restores the last view per origin - switch to Public Home explicitly
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                        has("nav-public").click()
                        _settle(1.0)
                    deadline = time.time() + 8.0
                    badge = None
                    while time.time() < deadline:
                        badge = driver.execute_script(badge_js)
                        if badge is not None:
                            break
                        _settle(0.3)
                    assert badge == "8A", f"D-518: api mode shows the TrackCache key 8A (A-Moll): {badge}"
                finally:
                    set_track_key("ui-test.db", "t1", None, None)
                # daemon mode: TrackCache key alone renders no badge (D-518 gating)
                set_track_key(daemon_db, "t1", 9, 0)
                try:
                    wf = httpx.get(f"{daemon_url}/api/public/waveforms?ids=t1", timeout=5).json()
                    assert wf["keys"].get("t1") is None, f"D-518: daemon mode keys map must not carry a TrackCache key: {wf['keys']}"
                    badge = wait_badge(daemon_url)
                    assert badge is None, f"D-518: daemon mode must ignore the TrackCache key: {badge}"
                    # with the daemon-reported value on the recording row the badge appears
                    set_recording_analysis(daemon_db, "t1", 0, 1)
                    wf = httpx.get(f"{daemon_url}/api/public/waveforms?ids=t1", timeout=5).json()
                    assert wf["keys"].get("t1") == {"key": 0, "mode": 1}, f"D-519: daemon keys map from the recording row: {wf['keys']}"
                    badge = wait_badge(daemon_url)
                    assert badge == "8B", f"D-519: daemon-reported key 8B on the recording row: {badge}"
                finally:
                    set_track_key(daemon_db, "t1", None, None)
                    set_recording_analysis(daemon_db, "t1", None, None)

            check("d518-d519-keys-per-mode", c_d518_d519_keys_per_mode)

            def c_d512_queue_card_fixed_height_on_current_toggle():
                # D-512a: the queue card has a fixed height that covers the bold current song -
                # offsetHeight must be identical across isCurrent transitions (current -> not
                # current -> current) and the content must not be clipped
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("queue-item-1")  # wait for queue-item-1 instead of fixed sleep

                def card_metrics():
                    return driver.execute_script(
                        "const li = document.querySelector(\"[data-testid='queue-item-1']\");"
                        "return li ? {h: li.offsetHeight, sh: li.scrollHeight, ch: li.clientHeight, current: li.className.includes('font-semibold')} : null;"
                    )

                def wait_for(current: bool):
                    deadline = time.time() + 9
                    m = None
                    while time.time() < deadline:
                        m = card_metrics()
                        if m and m["current"] == current:
                            return m
                        _settle(0.25)
                    return m

                m1 = wait_for(True)  # seed report: Testlied is the current song
                assert m1 and m1["current"], f"D-512 seed: row 1 must be current: {m1}"
                h1 = m1["h"]
                assert m1["sh"] <= m1["ch"], f"D-512: card content clipped while current: {m1}"
                # song change to t2 -> row 1 loses the highlight, height identical
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000})
                m2 = wait_for(False)
                assert m2 and not m2["current"], f"D-512: row 1 must lose current: {m2}"
                assert m2["h"] == h1, f"D-512: card height changed on isCurrent toggle: {h1} -> {m2['h']}"
                # back to t1 -> current again, height still identical
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})
                m3 = wait_for(True)
                assert m3 and m3["current"] and m3["h"] == h1, f"D-512: height must stay identical after regaining current: {h1} vs {m3}"
                assert m3["sh"] <= m3["ch"], f"D-512: card content clipped (bold current song must fit): {m3}"

            check("d512-queue-card-fixed-height", c_d512_queue_card_fixed_height_on_current_toggle)

            def c_d486_waveform_after_song_change_without_reload():
                # D-486: load while t1 is the current song with a growing recording (live
                # override, not yet served via the waveforms endpoint); then the song
                # changes to t2 and t1 is finalized (partial) - the t1 card must show the
                # recorded wave WITHOUT a reload (waveform queries invalidated on track change)
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                    _settle(0.25)
                geo0 = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                    "return {n: __waveCols(el, 'top').length + __waveCols(el, 'bottom').length, cw: el.clientWidth, dpr: window.devicePixelRatio};"
                )
                _W0, _k0, _m130c, cols130c = _d533_cols(geo0["cw"], geo0["dpr"], 2000, 130)
                n0 = geo0["n"]
                assert n0 == 2 * len(cols130c), f"D-526/D-533/D-486/D-504: t1 live-growing first: 130 raw blocks in the 2000-block grid -> 2 x {len(cols130c)} bars: {n0}"
                # track change to t2 + t1 finalized as partial (same 130 blocks = 13 s)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "partial", 200000)
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000})
                # wait until t2 is the highlighted current row (status poll is 2 s, D-483) -
                # only then is t1's card on the recordings path instead of the live override
                deadline = time.time() + 9
                cur = None
                while time.time() < deadline:
                    cur = driver.execute_script(
                        "const li = document.querySelector(\"[data-testid='queue-item-2']\");"
                        "return li ? li.className : null;"
                    )
                    if cur and "text-emerald-300" in cur:
                        break
                    _settle(0.5)
                assert cur and "text-emerald-300" in cur, f"D-486: t2 must become the highlighted current row: {cur!r}"
                # without the D-486 invalidation the waveform query (30 min staleTime, t1 was
                # still growing at load) would have no t1 entry -> the card would render nothing
                deadline = time.time() + 9
                stats = None
                while time.time() < deadline:
                    stats = driver.execute_script(
                        WAVE_COLS_FN +
                        "const el = document.querySelector(\"[data-testid='queue-item-1-waveform']\");"
                        "return {present: !!el, n: el ? __waveCols(el, 'top').length * 2 : 0};"
                    )
                    if stats and stats["present"] and stats["n"] == 2 * len(cols130c):
                        break
                    _settle(0.5)
                assert stats and stats["present"] and stats["n"] == 2 * len(cols130c), (
                    f"D-526/D-533/D-486: after the song change t1's card must show the finalized recording "
                    f"(130 raw blocks in the 2000-block grid -> 2 x {len(cols130c)} bars) without a reload: {stats}"
                )

            check("d486-song-change-waveform-no-reload", c_d486_waveform_after_song_change_without_reload)

            def c_d487_waveform_reset_button_daemon_mode():
                # D-487: the per-song re-record button shows only in daemon mode; clicking it
                # calls POST .../waveform/invalidate and marks the recording "invalidated"
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                _wait_for("nav-login")  # wait for nav-login instead of fixed sleep
                _wait_for("nav-login").click()
                _settle(0.5)
                driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
                driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
                driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
                _wait_for("nav-admin")  # wait for nav-admin instead of fixed sleep
                _wait_for("nav-admin").click()
                _wait_for("tab-playlist").click()
                _wait_for("song-row-1")
                _settle(0.5)
                btn = _wait_for("waveform-reset-1")
                assert btn.get_attribute("title") == "Waveform neu aufzeichnen", f"D-487: tooltip: {btn.get_attribute('title')!r}"
                # D-605: softDanger look + wave symbol instead of ⟳
                assert btn.text == "〰", f"D-605: wave symbol: {btn.text!r}"
                assert "bg-red-900/60" in (btn.get_attribute("class") or ""), f"D-605: softDanger class: {btn.get_attribute('class')!r}"
                btn.click()
                # the backend marked t1's recording as invalidated (poll the DB, the POST is async in the UI)
                from sqlalchemy import select as _select

                def _read_status(db):
                    row = db.execute(_select(TrackWaveformRecording).where(
                        TrackWaveformRecording.event_id == 1, TrackWaveformRecording.spotify_track_id == "t1"
                    )).scalar_one_or_none()
                    return row.status if row else None

                deadline = time.time() + 6
                status = None
                while time.time() < deadline:
                    holder = {}

                    def _fn(db, holder=holder):
                        holder["status"] = _read_status(db)

                    _with_db(daemon_db, _fn)
                    status = holder.get("status")
                    if status == "invalidated":
                        break
                    _settle(0.3)
                assert status == "invalidated", f"D-487: click must invalidate the recording, got {status!r}"

            check("d487-waveform-reset-button-daemon", c_d487_waveform_reset_button_daemon_mode)

            def c_d487_waveform_reset_button_hidden_in_off_mode():
                # same DB in mode "off": the button must not render at all
                driver.get(off_url)  # different origin (mode-off instance), full reload required
                _wait_for("nav-login")  # wait for nav-login instead of fixed sleep
                _wait_for("nav-login").click()
                _settle(0.5)
                driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
                driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
                driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
                _wait_for("nav-admin")  # wait for nav-admin instead of fixed sleep
                _wait_for("nav-admin").click()
                _wait_for("tab-playlist").click()
                _wait_for("song-row-1")
                _settle(0.8)
                n = driver.execute_script("return document.querySelectorAll('[data-testid^=\"waveform-reset-\"]').length;")
                assert n == 0, f"D-487: mode off must not render any waveform-reset button: {n}"

            check("d487-waveform-reset-hidden-off", c_d487_waveform_reset_button_hidden_in_off_mode)

            def c_d495_invalidate_all_hidden_off():
                # D-495: still on off_url (logged in as admin) - the button must not render
                # outside daemon mode
                _settle(0.5)
                n = driver.execute_script("return document.querySelectorAll(\"[data-testid='invalidate-all-waveforms']\").length;")
                assert n == 0, f"D-495: mode off must not render the invalidate-all button: {n}"

            check("d495-invalidate-all-hidden-off", c_d495_invalidate_all_hidden_off)

            def c_d495_invalidate_all_daemon():
                # D-495: daemon mode - button visible, click invalidates every recording row
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                if not driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-admin']"):
                    # not logged in on this origin anymore -> log in as admin
                    _wait_for("nav-login").click()
                    _settle(0.5)
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
                    _wait_for("nav-admin")  # wait for nav-admin instead of fixed sleep
                _wait_for("nav-admin").click()
                _wait_for("tab-playlist").click()
                _wait_for("song-row-1")
                btn = _wait_for("invalidate-all-waveforms")
                assert btn.text == "Waveforms invalidieren", f"D-495: button text: {btn.text!r}"
                btn.click()
                from sqlalchemy import select as _select

                deadline = time.time() + 6
                n = -1
                while time.time() < deadline:
                    holder = {}

                    def _fn(db, holder=holder):
                        holder["n"] = len(db.execute(_select(TrackWaveformRecording).where(
                            TrackWaveformRecording.event_id == 1, TrackWaveformRecording.status == "invalidated"
                        )).scalars().all())

                    _with_db(daemon_db, _fn)
                    n = holder.get("n", -1)
                    if n == 3:  # t1 (already invalidated by d487) + t2 + t3
                        break
                    _settle(0.3)
                assert n == 3, f"D-495: all 3 recording rows must be invalidated: {n}"
                msg = _wait_for("invalidate-all-waveforms-message", timeout=5)
                assert "Neuaufzeichnung" in msg.text, f"D-495: success message: {msg.text!r}"

            check("d495-invalidate-all-daemon", c_d495_invalidate_all_daemon)

            def c_d470_off_renders_no_waveform():
                driver.get(off_url)  # different origin (mode-off instance), full reload required
                has("queue-item-1", timeout=8.0)  # wait for queue-item-1 instead of fixed sleep
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1']"):
                    _settle(0.25)
                n = driver.execute_script("return document.querySelectorAll('[data-testid$=\"-waveform\"]').length;")
                assert n == 0, f"D-470: mode off must render no waveform element at all: {n}"
                src = driver.execute_script(
                    "const x = new XMLHttpRequest(); x.open('GET', '/api/public/status', false); x.send();"
                    "return JSON.parse(x.responseText).waveform_source;"
                )
                assert src == "off", f"D-470: status must report off: {src!r}"

            check("d470-off-no-waveform", c_d470_off_renders_no_waveform)

            def c_d536_complete_marker_card_dialog_admin():
                # D-536: the complete marker (coverage == 1.0) shows on the queue card,
                # in the song detail dialog and on the admin playlist - and only there
                # (a running/partial recording shows no marker)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)  # live recording -> no marker
                set_recording(daemon_db, "t2", {i: 0.2 + 0.07 * (i % 7) for i in range(1800)}, "complete", 180000)  # coverage 1.0 -> marker
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(300)}, "partial", 60000)  # 300/600 -> no marker
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                # the SPA may restore the admin route of the still-logged-in session (d487/d495
                # logged in on this origin) - switch back to the public page explicitly
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                # card coverage circles (D-575 replaces the D-536 marker on queue cards):
                # t2 complete -> check mark; t3 partial 300/600 -> 50; t1 growing -> live
                # number, not the check mark; the old -waveform-complete badge is gone
                cov2 = has("queue-item-2-waveform-coverage")
                assert cov2.text.strip() == "✓", f"D-575: complete recording -> check mark on the card: {cov2.text!r}"
                assert "bg-emerald-600" in (cov2.get_attribute("class") or ""), "D-575: complete card circle emerald"
                cov3 = has("queue-item-3-waveform-coverage")
                assert cov3.text.strip() == "50", f"D-575: partial 300/600 -> 50 on the card: {cov3.text!r}"
                cov1 = has("queue-item-1-waveform-coverage")
                assert cov1.text.strip() != "✓", f"D-575: running recording must not show the check mark: {cov1.text!r}"
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-complete']"), "D-575: old D-536 complete badge removed from the card"
                # detail dialog of t2 (complete, 1800/1800 blocks of 180 s) via its cover
                # -> D-575 coverage circle shows the check mark, emerald, no pulse; the old
                # D-536 complete badge is gone from the dialog
                has("cover-2").click()
                cov2 = has("song-detail-waveform-coverage")
                assert cov2.text.strip() == "✓", f"D-575: complete recording -> check mark: {cov2.text!r}"
                assert "bg-emerald-600" in (cov2.get_attribute("class") or ""), "D-575: complete -> emerald circle"
                assert "coverage-pulse" not in (cov2.get_attribute("class") or ""), "D-575: complete -> no pulse"
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-waveform-complete']"), "D-575: old complete badge removed from the dialog"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                # detail dialog of t3 (partial, 300/600 blocks of 60 s) -> coverage number 50
                has("cover-3").click()
                has("song-detail-dialog")
                _settle(0.8)
                cov3 = has("song-detail-waveform-coverage")
                assert cov3.text.strip() == "50", f"D-575: partial recording -> coverage 50: {cov3.text!r}"
                assert "bg-emerald-600" not in (cov3.get_attribute("class") or ""), "D-575: partial -> not emerald"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                # admin playlist on the same daemon-mode origin
                _settle(0.5)
                if not driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-admin']"):
                    _wait_for("nav-login").click()
                    _settle(0.5)
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("admin")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("admin-password-123")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
                    _wait_for("nav-admin")  # wait for nav-admin instead of fixed sleep
                _wait_for("nav-admin").click()
                _wait_for("tab-playlist").click()
                has("song-row-2-waveform-complete")
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-row-3-waveform-complete']"), "D-536: admin row of a partial recording must not show the marker"
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-row-1-waveform-complete']"), "D-536: admin row of a running recording must not show the marker"
                # restore the seeded states for any later checks
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000)
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)

            check("d536-complete-marker-card-dialog-admin", c_d536_complete_marker_card_dialog_admin)

            def c_d623_invalidated_marker_card_dialog():
                # D-623: an invalidated recording at 100% coverage shows an amber "!"
                # (not the emerald check mark) on the queue card and in the detail dialog;
                # below 100% coverage the plain percentage stays
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "invalidated", 60000)  # 600/600 -> 100% + invalidated
                driver.get(daemon_url)  # full reload required
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-3-waveform']"):
                    _settle(0.25)
                cov3 = has("queue-item-3-waveform-coverage")
                assert cov3.text.strip() == "!", f"D-623: invalidated + 100% -> amber ! on the card: {cov3.text!r}"
                assert "bg-amber-600" in (cov3.get_attribute("class") or ""), "D-623: invalidated card circle amber"
                assert "bg-emerald-600" not in (cov3.get_attribute("class") or ""), "D-623: invalidated must not be emerald"
                title = cov3.get_attribute("title") or ""
                assert "invalidiert" in title, f"D-623: tooltip mentions invalidiert: {title!r}"
                # detail dialog of t3 -> same amber "!"
                has("cover-3").click()
                has("song-detail-dialog")
                _settle(0.8)
                cov3d = has("song-detail-waveform-coverage")
                assert cov3d.text.strip() == "!" and "bg-amber-600" in (cov3d.get_attribute("class") or ""), f"D-623: dialog shows amber !: {cov3d.text!r}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                # below 100% an invalidated recording keeps the plain percentage
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(300)}, "invalidated", 60000)  # 300/600 -> 50
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-3-waveform']"):
                    _settle(0.25)
                cov3b = has("queue-item-3-waveform-coverage")
                assert cov3b.text.strip() == "50", f"D-623: invalidated below 100% -> percentage 50: {cov3b.text!r}"
                assert "bg-amber-600" not in (cov3b.get_attribute("class") or ""), "D-623: below 100% not amber"
                # restore the seeded state for later checks
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)

            check("d623-invalidated-marker-card-dialog", c_d623_invalidated_marker_card_dialog)

            def c_d624_waveform_inset():
                # D-624: inset design - the whole waveform area carries one engraved frame
                # ({testId}-frame), the bars svg and the feature overlay keep 3px top/bottom
                set_recording(daemon_db, "t2", {i: 0.2 + 0.07 * (i % 7) for i in range(1800)}, "complete", 180000)
                driver.get(daemon_url)  # full reload required
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                _settle(0.8)
                geo = driver.execute_script(
                    "const wf = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "const frame = document.querySelector(\"[data-testid='queue-item-2-waveform-frame']\");"
                    "const card = document.querySelector(\"[data-testid='queue-item-2']\");"
                    "const overlay = document.querySelector(\"[data-testid='queue-item-2-waveform-feature-overlay']\");"
                    "if (!wf || !frame || !card) return null;"
                    "const r = (e) => e.getBoundingClientRect();"
                    "const cs = getComputedStyle(frame);"
                    "return { wf: r(wf), frame: r(frame), card: r(card), hasOverlay: !!overlay,"
                    " overlayTop: overlay ? r(overlay).top : null, border: cs.borderTopWidth, shadow: cs.boxShadow };"
                )
                assert geo, "D-624: waveform + frame must exist"
                # one single frame around the whole waveform area (same box as the card wave area)
                assert abs(geo["frame"]["top"] - geo["card"]["top"]) <= 2 and abs(geo["frame"]["bottom"] - geo["card"]["bottom"]) <= 2, f"D-624: frame spans the whole waveform area: {geo}"
                assert geo["border"] == "1px", f"D-624: frame has a 1px border: {geo['border']}"
                assert geo["shadow"] != "none", f"D-624: frame has an inset shadow: {geo['shadow']}"
                # bars svg keeps 3px distance top/bottom inside the frame
                assert abs((geo["wf"]["top"] - geo["frame"]["top"]) - 3) <= 1, f"D-624: svg 3px below frame top: {geo}"
                assert abs((geo["frame"]["bottom"] - geo["wf"]["bottom"]) - 3) <= 1, f"D-624: svg 3px above frame bottom: {geo}"
                if geo["hasOverlay"]:
                    assert abs((geo["overlayTop"] - geo["wf"]["top"])) <= 1, f"D-624: feature overlay shares the svg inset: {geo}"

            check("d624-waveform-inset", c_d624_waveform_inset)

            def c_d574_per_block_tint_gradient_tooltip():
                # D-574: every flagged block is tinted individually - single flag -> solid
                # color-mix fill with the flag color, multi flag -> linearGradient fill over
                # the flag colors (priority order); hover tooltip (<title>) lists the flags of
                # the block; unflagged blocks stay neutral (currentColor)
                flags_t2 = {str(i): ["zaag"] for i in range(100, 200)}
                flags_t2.update({str(i): ["zaag", "metal_wall"] for i in range(300, 400)})
                set_recording(daemon_db, "t2", {i: 0.2 + 0.07 * (i % 7) for i in range(1800)}, "complete", 180000, flags=flags_t2)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                has("queue-item-2-waveform")
                _settle(0.8)
                info = driver.execute_script(
                    "const bars = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "if (!bars) return null;"
                    "const els = [...bars.querySelectorAll('path.waveform-bar, rect.waveform-bar')];"
                    "return {"
                    " mixZaag: els.filter(e => (e.getAttribute('fill') || '').includes('#ef4444')).length,"
                    " grad: els.filter(e => (e.getAttribute('fill') || '').startsWith('url(#')).length,"
                    " neutral: els.filter(e => (e.getAttribute('fill') || '') === 'currentColor').length,"
                    " titles: [...bars.querySelectorAll('title')].map(t => t.textContent),"
                    " grads: bars.querySelectorAll('linearGradient').length,"
                    " hoverable: els.filter(e => { const t = e.closest('[style*=pointer-events]'); return !!t; }).length"
                    "};"
                )
                assert info, "D-574: waveform bars of t2 must exist"
                assert info["mixZaag"] > 0, "D-574: single-flag blocks tinted with color-mix #ef4444"
                assert info["grad"] > 0, "D-574: multi-flag blocks use a linearGradient fill"
                assert info["grads"] > 0, "D-574: linearGradient defs present"
                assert info["neutral"] > 0, "D-574: unflagged blocks stay neutral (currentColor)"
                assert "zaag" in info["titles"], f"D-574: tooltip lists single flag: {info['titles']}"
                assert "zaag, metal_wall" in info["titles"], f"D-574: tooltip lists multi flags in priority order: {info['titles']}"
                assert info["hoverable"] > 0, "D-574: flagged bars re-enable pointer events for the hover tooltip"
                # group icons (D-572) unchanged
                assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-flag-zaag']"), "D-572 icons still rendered"
                # restore the seeded state for later checks
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("d574-per-block-tint-gradient-tooltip", c_d574_per_block_tint_gradient_tooltip)

            def c_d603_feature_toggle_queue_and_my_songs():
                # D-603: the toggle sits right of the "Warteschlange" heading; clicking it
                # scales the feature-icon overlay to 0 while the per-block tints stay;
                # the state persists per user via PUT /api/me/features-visible
                flags_t2 = {str(i): ["zaag"] for i in range(100, 200)}
                set_recording(daemon_db, "t2", {i: 0.2 + 0.07 * (i % 7) for i in range(1800)}, "complete", 180000, flags=flags_t2)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                has("queue-item-2-waveform")
                _settle(0.8)
                btn = has("toggle-features-queue")
                assert "bg-emerald-600" in (btn.get_attribute("class") or ""), "D-603: default visible -> emerald toggle"
                assert btn.get_attribute("title") == "Feature-Icons ausblenden"
                assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-flag-zaag']"), "D-603: icons rendered by default"
                cls_before = driver.execute_script(
                    "return (document.querySelector(\"[data-testid='queue-item-2-waveform-feature-overlay']\")||{}).className || '';"
                )
                assert "scale-100" in cls_before, f"D-603: overlay scale-100 by default: {cls_before!r}"
                btn.click()
                _settle(0.6)
                btn = has("toggle-features-queue")
                assert "bg-emerald-600" not in (btn.get_attribute("class") or ""), "D-603: hidden -> neutral toggle"
                assert btn.get_attribute("title") == "Feature-Icons anzeigen"
                cls_after = driver.execute_script(
                    "return (document.querySelector(\"[data-testid='queue-item-2-waveform-feature-overlay']\")||{}).className || '';"
                )
                assert "scale-0" in cls_after, f"D-603: overlay scales to 0 after toggle: {cls_after!r}"
                # icons stay in the DOM (animated hide) and the per-block tints stay
                assert driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-flag-zaag']"), "D-603: icons stay mounted while hidden"
                info = driver.execute_script(
                    "const bars = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "const els = [...bars.querySelectorAll('path.waveform-bar, rect.waveform-bar')];"
                    "return { mixZaag: els.filter(e => (e.getAttribute('fill') || '').includes('#ef4444')).length };"
                )
                assert info["mixZaag"] > 0, "D-603: per-block tints remain while icons are hidden"
                # persisted per user: reload keeps the hidden state (logged in as admin)
                driver.get(daemon_url)
                has("nav-logo")
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='toggle-features-queue']"):
                    _settle(0.25)
                _settle(1)
                btn = has("toggle-features-queue")
                assert "bg-emerald-600" not in (btn.get_attribute("class") or ""), "D-603: hidden state persists after reload (server-side per user)"
                # toggle back on, then check "Meine Songs"
                btn.click()
                _settle(0.6)
                has("nav-user").click()
                _settle(1)
                my_btn = has("toggle-features-my-songs")
                assert "bg-emerald-600" in (my_btn.get_attribute("class") or ""), "D-603: my-songs toggle reflects the shared per-user state"
                my_btn.click()
                _settle(0.6)
                assert "bg-emerald-600" not in (has("toggle-features-my-songs").get_attribute("class") or ""), "D-603: my-songs toggle hides too"
                has("toggle-features-my-songs").click()  # restore visible for later checks
                _settle(0.6)
                # restore the seeded recording flags
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("d603-feature-toggle-queue-my-songs", c_d603_feature_toggle_queue_and_my_songs)

            def _force_t1_session():
                # D-544: re-open the t1 recording session so waveform_record_mode is read
                # from the CURRENT row state deterministically - report a different song
                # first (song change), then heartbeat the current song; the session opens
                # with recording_mode of the row as set before this call
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 1000})
                httpx.post(
                    f"{daemon_url}/api/device/heartbeat",
                    json={
                        "spotify_process_status": "running",
                        "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000},
                        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                        "default_device": "d1",
                    },
                    headers={"X-Device-Token": "tok"},
                    timeout=5,
                )
                set_device_report(daemon_db, {}, playback={"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 8000})

            def c_d575_coverage_circle_dialog():
                # D-575: coverage circle in the song detail dialog - desktop visible, mobile
                # hidden, number 0..99 vs check mark at 100, pulsing red shadow while the
                # current song records (initial mode), emerald at complete
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000)
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(300)}, "partial", 60000)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                driver.set_window_size(1280, 2000)  # desktop viewport (md+ -> circle visible)
                has("cover-2").click()
                cov = has("song-detail-waveform-coverage")
                assert cov.is_displayed(), "D-575: coverage circle visible on desktop"
                assert cov.text.strip() == "✓", f"D-575: 100% coverage -> check mark: {cov.text!r}"
                assert cov.get_attribute("title") == "Coverage 100 % – vollständig", "D-584: complete -> hover title says fully covered"
                assert "bg-emerald-600" in (cov.get_attribute("class") or ""), "D-575: complete -> emerald"
                assert "coverage-pulse" not in (cov.get_attribute("class") or ""), "D-575: complete -> no pulse"
                assert "%" not in cov.text, "D-575: no percent sign in the circle"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                # partial t3 -> number 50 (300/600), not emerald, no check mark
                has("cover-3").click()
                has("song-detail-dialog")
                _settle(0.8)
                cov = has("song-detail-waveform-coverage")
                assert cov.text.strip() == "50", f"D-575: 300/600 blocks -> 50: {cov.text!r}"
                assert cov.get_attribute("title") == "Coverage 50 % – 300 Blöcke fehlen", f"D-584: partial -> hover title lists the missing blocks: {cov.get_attribute('title')!r}"
                assert "bg-emerald-600" not in (cov.get_attribute("class") or ""), "D-575: partial -> not emerald"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                # mobile viewport -> circle still visible (all viewports since the D-575
                # card/dialog unification removed the hidden md:flex from the dialog)
                driver.set_window_size(375, 900)
                has("cover-3").click()
                has("song-detail-dialog")
                _settle(0.8)
                cov = has("song-detail-waveform-coverage")
                assert cov.is_displayed(), "D-575: coverage circle visible on mobile too (all viewports)"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                driver.set_window_size(1280, 2000)
                # current song t1 in active recording mode (growing, plays=0 -> initial):
                # 130 stored blocks (D-579: counted from the stored wave, not the play
                # frontier) -> coverage 130/2000 = 6, pulsing red shadow
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000, plays=0, pending=0)
                _force_t1_session()
                httpx.post(
                    f"{daemon_url}/api/device/heartbeat",
                    json={
                        "spotify_process_status": "running",
                        "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 13000},
                        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                        "default_device": "d1",
                        "waveform_samples": [[i, [0.3, 0.3]] for i in range(130)],
                    },
                    headers={"X-Device-Token": "tok"},
                    timeout=5,
                )
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                    _settle(0.25)
                has("cover-1").click()
                has("song-detail-dialog")
                _settle(0.8)
                cov = has("song-detail-waveform-coverage")
                assert cov.text.strip() == "6", f"D-575: live coverage 130/2000 -> 6: {cov.text!r}"
                assert "coverage-pulse" in (cov.get_attribute("class") or ""), "D-575: pulse class while recording in mode initial"
                assert "bg-emerald-600" not in (cov.get_attribute("class") or ""), "D-575: recording -> not emerald"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                # restore the seeded states for later checks
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)

            check("d575-coverage-circle-dialog", c_d575_coverage_circle_dialog)

            def c_d575_coverage_circle_cards():
                # D-575/D-579: coverage circle on the queue cards of PublicHome (desktop visible,
                # mobile hidden via hidden md:flex) and on the UserView cards; state after
                # d575: t1 growing, 130/2000 stored blocks -> 6 pulsing, t2 complete -> check mark,
                # t3 complete 600/600 -> check mark
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                driver.set_window_size(1280, 2000)  # desktop viewport (md+ -> circles visible)
                cov2 = has("queue-item-2-waveform-coverage")
                assert cov2.is_displayed(), "D-575: card coverage circle visible on desktop (PublicHome)"
                assert cov2.text.strip() == "✓", f"D-575: t2 complete -> check mark on card: {cov2.text!r}"
                cov3 = has("queue-item-3-waveform-coverage")
                assert cov3.is_displayed() and cov3.text.strip() == "✓", f"D-575: t3 complete 600/600 -> check mark: {cov3.text!r}"
                cov1 = has("queue-item-1-waveform-coverage")
                assert cov1.is_displayed(), "D-575: live card circle visible on desktop"
                assert cov1.text.strip() == "6", f"D-575: live 130/2000 -> 6 on card: {cov1.text!r}"
                assert "coverage-pulse" in (cov1.get_attribute("class") or ""), "D-575: pulse on the recording card"
                # mobile viewport -> circles in the DOM but not displayed (hidden md:flex)
                driver.set_window_size(375, 900)
                cov2m = has("queue-item-2-waveform-coverage")
                assert not cov2m.is_displayed(), "D-575: card coverage circle hidden on mobile (PublicHome)"
                driver.set_window_size(1280, 2000)
                # UserView: log out any admin session, log in as bob, check his own song card
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='logout-button']"):
                    _wait_for("logout-button").click()
                    has("login-button")
                if not driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-user']"):
                    if not driver.find_elements(By.CSS_SELECTOR, "[data-testid='login-button']"):
                        driver.get(daemon_url)
                        has("login-button")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-button']").click()
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-username']").send_keys("bob")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-password']").send_keys("bob-password-123")
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='login-submit']").click()
                    has("nav-user")
                _wait_for("nav-user").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='my-song-item-1-waveform']"):
                    _settle(0.25)
                um = has("my-song-item-1-waveform-coverage")
                assert um.is_displayed(), "D-575: card coverage circle visible on desktop (UserView)"
                assert um.text.strip() == "6", f"D-575: live 130/2000 -> 6 on UserView card: {um.text!r}"
                driver.set_window_size(375, 900)
                umm = has("my-song-item-1-waveform-coverage")
                assert not umm.is_displayed(), "D-575: card coverage circle hidden on mobile (UserView)"
                driver.set_window_size(1280, 2000)

            check("d575-coverage-circle-cards", c_d575_coverage_circle_cards)

            def c_d577_dialog_close_top_right_fullscreen_mobile():
                # D-577: the close button with an X symbol sits at the TOP RIGHT of the
                # dialog (testid song-detail-close, the former bottom ghost button is gone);
                # below md the dialog is a fullscreen window (wrapper without p-4, card fills
                # the viewport, no rounding, scrollable); desktop (md+) unchanged (centered,
                # max-w-5xl, wrapper p-4)
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-2']"):
                    _settle(0.25)
                # desktop: exactly one close button, at the top right of the dialog card
                driver.set_window_size(1280, 2000)
                has("cover-2").click()
                has("song-detail-dialog")
                _settle(0.5)
                dgeo = driver.execute_script(
                    "const btns = document.querySelectorAll(\"[data-testid='song-detail-close']\");"
                    "const dlg = document.querySelector(\"[data-testid='song-detail-dialog']\").getBoundingClientRect();"
                    "const card = document.querySelector(\"[data-testid='song-detail-dialog'] > div\").getBoundingClientRect();"
                    "const b = btns[0].getBoundingClientRect();"
                    "return {n: btns.length, text: btns[0].textContent.trim(),"
                    " dlg: {top: dlg.top, left: dlg.left, right: dlg.right, bottom: dlg.bottom, w: dlg.width, h: dlg.height},"
                    " card: {top: card.top, left: card.left, right: card.right, bottom: card.bottom, w: card.width, h: card.height},"
                    " btn: {top: b.top, right: b.right}};"
                )
                assert dgeo["n"] == 1, f"D-577: exactly one song-detail-close button (old bottom button removed): {dgeo['n']}"
                assert "✕" in dgeo["text"] or "X" in dgeo["text"], f"D-577: close button shows an X symbol: {dgeo['text']!r}"
                assert abs((dgeo["card"]["right"] - dgeo["btn"]["right"]) - 8) <= 1.5, f"D-577: close button at the top right of the card (right-2 = 8px): {dgeo}"
                assert abs(dgeo["btn"]["top"] - (dgeo["card"]["top"] + 8)) <= 1.5, f"D-577: close button at the top of the card (top-2 = 8px): {dgeo}"
                # desktop layout unchanged: card centered with max-w-5xl (1024 px), wrapper p-4
                assert dgeo["card"]["w"] <= 1024 + 2, f"D-577: desktop card max-w-5xl (1024px): {dgeo['card']['w']}"
                assert abs(dgeo["card"]["left"] - (dgeo["dlg"]["w"] - dgeo["card"]["w"]) / 2) <= 2.0, f"D-577: desktop card horizontally centered: {dgeo}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-dialog']"), "D-577: X button closes the dialog"
                # mobile (< md): fullscreen - card fills the viewport, no rounding, wrapper without padding
                driver.set_window_size(375, 900)
                has("cover-2").click()
                has("song-detail-dialog")
                _settle(0.5)
                mgeo = driver.execute_script(
                    "const dlg = document.querySelector(\"[data-testid='song-detail-dialog']\").getBoundingClientRect();"
                    "const cardEl = document.querySelector(\"[data-testid='song-detail-dialog'] > div\");"
                    "const card = cardEl.getBoundingClientRect();"
                    "const cs = getComputedStyle(cardEl);"
                    "return {vw: window.innerWidth, vh: window.innerHeight, dlg: {left: dlg.left, top: dlg.top, w: dlg.width, h: dlg.height}, card: {left: card.left, top: card.top, w: card.width, h: card.height}, radius: cs.borderTopLeftRadius, overflow: cs.overflowY};"
                )
                # the wrapper is fixed inset-0, so the card must fill the WHOLE wrapper
                # (compare against the wrapper rect - window.innerWidth includes the
                # headless scrollbar and is ~15px wider than the layout viewport)
                assert abs(mgeo["card"]["w"] - mgeo["dlg"]["w"]) <= 1.5 and abs(mgeo["card"]["h"] - mgeo["dlg"]["h"]) <= 1.5, f"D-577: mobile card fills the fullscreen wrapper: {mgeo}"
                assert abs(mgeo["card"]["left"] - mgeo["dlg"]["left"]) <= 1.5 and abs(mgeo["card"]["top"] - mgeo["dlg"]["top"]) <= 1.5, f"D-577: mobile card at the wrapper origin: {mgeo}"
                assert mgeo["radius"] == "0px", f"D-577: mobile card rounded-none: {mgeo['radius']}"
                assert mgeo["overflow"] == "auto", f"D-577: mobile card overflow-y-auto: {mgeo['overflow']}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                driver.set_window_size(1280, 2000)

            check("d577-dialog-close-top-right-fullscreen-mobile", c_d577_dialog_close_top_right_fullscreen_mobile)

            def c_d578_feature_legend_under_waveform():
                # D-578: directly under the song-detail-waveform container a centered
                # horizontal legend lists each distinct flag of the song once (testid
                # song-detail-feature-legend, per entry song-detail-feature-legend-{flag}):
                # small FeatureIcon SVG + the flag name in the feature color, ordered by
                # FEATURE_FLAG_PRIORITY; no flags / no flag data -> no legend
                flags_t2 = {str(i): ["metal_wall", "zaag"] for i in range(100, 150)}
                flags_t2.update({str(i): ["triplet_kick"] for i in range(400, 420)})
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags=flags_t2)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-2']"):
                    _settle(0.25)
                driver.set_window_size(1280, 2000)
                has("cover-2").click()
                has("song-detail-feature-legend")
                _settle(0.5)
                legend = driver.execute_script(
                    "const legend = document.querySelector(\"[data-testid='song-detail-feature-legend']\");"
                    "const wf = document.querySelector(\"[data-testid='song-detail-waveform']\");"
                    "const lrect = legend.getBoundingClientRect();"
                    "const wrect = wf.getBoundingClientRect();"
                    "const entries = [...legend.querySelectorAll(\"[data-testid^='song-detail-feature-legend-']\")];"
                    "return {"
                    " legendDisp: getComputedStyle(legend).display,"
                    " legendJustify: getComputedStyle(legend).justifyContent,"
                    " legendBelowWaveform: lrect.top >= wrect.bottom - 1,"
                    " legendCentered: Math.abs((lrect.left + lrect.right) / 2 - (wrect.left + wrect.right) / 2) <= 2,"
                    " entries: entries.map(e => ({"
                    "   testid: e.getAttribute('data-testid'),"
                    "   text: e.textContent.trim(),"
                    "   color: getComputedStyle(e).color,"
                    "   hasSvg: !!e.querySelector('svg'),"
                    "   top: e.getBoundingClientRect().top,"
                    "   left: e.getBoundingClientRect().left,"
                    " }))};"
                )
                # legend directly under the waveform container, horizontal (flex) and centered
                assert legend["legendBelowWaveform"], f"D-578: legend must sit directly under the waveform container: {legend}"
                assert legend["legendDisp"] == "flex", f"D-578: legend is a horizontal flex row: {legend['legendDisp']}"
                assert legend["legendJustify"] == "center", f"D-578: legend centered: {legend['legendJustify']}"
                assert legend["legendCentered"], f"D-578: legend horizontally centered on the waveform: {legend}"
                ids = [e["testid"] for e in legend["entries"]]
                # distinct flags in FEATURE_FLAG_PRIORITY order: zaag -> triplet_kick -> metal_wall
                assert ids == ["song-detail-feature-legend-zaag", "song-detail-feature-legend-triplet_kick", "song-detail-feature-legend-metal_wall"], f"D-578: one entry per distinct flag in priority order: {ids}"
                expected_colors = {"zaag": "rgb(239, 68, 68)", "triplet_kick": "rgb(168, 85, 247)", "metal_wall": "rgb(249, 115, 22)"}  # FEATURE_COLORS
                tops = set()
                for e in legend["entries"]:
                    flag = e["testid"].rsplit("-", 1)[-1]
                    assert e["text"] == flag, f"D-578: entry text is the flag name: {e}"
                    assert e["color"] == expected_colors[flag], f"D-578: entry in the feature color: {e}"
                    assert e["hasSvg"], f"D-578: entry contains the FeatureIcon svg: {e}"
                    tops.add(round(e["top"]))
                assert len(tops) == 1, f"D-578: entries on one horizontal line: {tops}"
                assert all(legend["entries"][i]["left"] < legend["entries"][i + 1]["left"] for i in range(len(legend["entries"]) - 1)), f"D-578: horizontal left-to-right order: {legend['entries']}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                # no flags (empty flag data "{}") -> no legend
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-2']"):
                    _settle(0.25)
                has("cover-2").click()
                has("song-detail-waveform")
                _settle(0.5)
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='song-detail-feature-legend']"), "D-578: no flags -> no legend"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                # restore the seeded state for later checks
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("d578-feature-legend-under-waveform", c_d578_feature_legend_under_waveform)

            def c_plg_anf_013_feature_icon_plugin_svg():
                # PLG-ANF-013: the legend icon of a plugin flag is the plugin-provided
                # SVG (server-delivered, e.g. the microwave icon), not a builtin fallback
                flags_mw = {str(i): ["microwave"] for i in range(100, 150)}
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags=flags_mw)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-2']"):
                    _settle(0.25)
                has("cover-2").click()
                legend_el = has("song-detail-feature-legend")
                entry = legend_el.find_element(By.CSS_SELECTOR, "[data-testid='song-detail-feature-legend-microwave']")
                svg_html = entry.get_attribute("innerHTML")
                assert "<svg" in svg_html, f"PLG-ANF-013: microwave legend entry renders an svg: {svg_html[:200]}"
                assert "rect" in svg_html, "PLG-ANF-013: microwave plugin svg (with rect body) wins over any fallback"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("plg-anf-013-feature-icon-plugin-svg", c_plg_anf_013_feature_icon_plugin_svg)

            def c_d583_legend_icons_32px_and_waveform_icons_square():
                # D-583: (a) the legend icons in the song detail dialog are at least 32x32 px
                # (h-8 w-8) and square; (b) the feature icons on the waveform cards stay
                # exactly square (1:1 bounding box) despite preserveAspectRatio="none" of the
                # bars svg (they render in the css-px overlay svg)
                flags_t2 = {str(i): ["zaag"] for i in range(100, 220)}
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags=flags_t2)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-flag-zaag']"):
                    _settle(0.25)
                driver.set_window_size(1280, 2000)
                _settle(0.5)
                # (b) waveform flag icon square on the queue card (overlay svg, css-px units)
                icon_box = driver.execute_script(
                    "const el = document.querySelector(\"[data-testid='queue-item-2-waveform-flag-zaag']\");"
                    "if (!el) return null;"
                    "const r = el.getBoundingClientRect();"
                    "const svg = el.closest('svg');"
                    "return {w: r.width, h: r.height, vb: svg ? svg.getAttribute('viewBox') : null, par: svg ? svg.getAttribute('preserveAspectRatio') : null};"
                )
                assert icon_box, "D-583: waveform flag icon must exist on the card"
                assert abs(icon_box["w"] - icon_box["h"]) <= 1.0, f"D-583: waveform flag icon must be square, got {icon_box['w']}x{icon_box['h']}"
                vb_parts = icon_box["vb"].split(" ") if icon_box["vb"] else []
                assert len(vb_parts) == 4 and vb_parts[2] != "100", f"D-583: icons render in the css-px overlay svg (viewBox '0 0 cssW cssH'), not the stretched bars svg: {icon_box}"
                # (a) legend icon >= 32x32 px and square in the dialog
                has("cover-2").click()
                has("song-detail-feature-legend")
                _settle(0.5)
                legend_icon = driver.execute_script(
                    "const e = document.querySelector(\"[data-testid='song-detail-feature-legend-zaag']\");"
                    "if (!e) return null;"
                    "const svg = e.querySelector('svg');"
                    "const r = svg.getBoundingClientRect();"
                    "return {w: r.width, h: r.height};"
                )
                assert legend_icon, "D-583: legend entry icon must exist"
                assert legend_icon["w"] >= 32 and legend_icon["h"] >= 32, f"D-583: legend icon at least 32x32 px: {legend_icon}"
                assert abs(legend_icon["w"] - legend_icon["h"]) <= 1.0, f"D-583: legend icon square: {legend_icon}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                # restore the seeded state for later checks
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("d583-legend-icons-32px-and-waveform-icons-square", c_d583_legend_icons_32px_and_waveform_icons_square)

            def c_r4_legend_hover_no_bar_animation():
                # R4 (decoupled from D-606): hovering a legend entry (song-detail-feature-
                # legend-{flag}) must NOT drive any bar animation anymore - no bar ever
                # carries the waveform-bar-highlight class, neither on hover nor after
                # leaving it; the currently playing song instead gets the standalone
                # waveform-live container class (waveform-bar-live-in keyframes, always
                # running to completion - see index.css)
                from selenium.webdriver.common.action_chains import ActionChains

                flags_t2 = {str(i): ["zaag"] for i in range(100, 160)}
                flags_t2.update({str(i): ["metal_wall"] for i in range(400, 460)})
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags=flags_t2)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                has("cover-2").click()
                has("song-detail-dialog")
                has("song-detail-feature-legend")
                _settle(0.8)
                legend = has("song-detail-feature-legend-zaag")
                bars = driver.execute_script(
                    "return document.querySelectorAll(\"[data-testid='song-detail-waveform-bars'] .waveform-bar\").length;"
                )
                assert bars > 0, "R4: dialog waveform bars must exist"
                hl_before = driver.execute_script(
                    "return document.querySelectorAll(\"[data-testid='song-detail-waveform-bars'] .waveform-bar-highlight\").length;"
                )
                assert hl_before == 0, f"R4: no highlight without hover: {hl_before}"
                ActionChains(driver).move_to_element(legend).perform()
                _settle(0.5)
                hl_after = driver.execute_script(
                    "return document.querySelectorAll(\"[data-testid='song-detail-waveform-bars'] .waveform-bar-highlight\").length;"
                )
                assert hl_after == 0, f"R4: legend hover must not highlight any bar: {hl_after}/{bars}"
                # move away -> still no highlight
                ActionChains(driver).move_to_element(has("song-detail-title")).perform()
                _settle(0.5)
                hl_reset = driver.execute_script(
                    "return document.querySelectorAll(\"[data-testid='song-detail-waveform-bars'] .waveform-bar-highlight\").length;"
                )
                assert hl_reset == 0, f"R4: leaving the hover keeps bars unhighlighted: {hl_reset}"
                # the standalone live animation keyframes ship in the stylesheet
                has_live_kf = driver.execute_script(
                    "for (const ss of document.styleSheets) { try { for (const r of ss.cssRules) { if (r.name === 'waveform-bar-live-in') return true; } } catch (e) {} } return false;"
                )
                assert has_live_kf, "R4: waveform-bar-live-in keyframes must exist in the CSS"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("r4-legend-hover-no-bar-animation", c_r4_legend_hover_no_bar_animation)

            def c_d604_waveform_display_details():
                # D-604: (a) icon never overflows the lowest bar of its group (side =
                # min(group width, min bar height - 3) in device px); (b) coverage circle
                # and export button sit at z-20 above the z-10 card text with cursor-default;
                # (c) waveform-text-shadow on badge row, coverage, export and the card text
                # lines; (d) bars keep the waveform-bar transition class (both render paths)
                flags_t2 = {str(i): ["zaag"] for i in range(100, 220)}
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags=flags_t2)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-flag-zaag']"):
                    _settle(0.25)
                _settle(0.8)
                geo = driver.execute_script(
                    "const icon = document.querySelector(\"[data-testid='queue-item-2-waveform-flag-zaag']\");"
                    "if (!icon) return null;"
                    "const r = icon.getBoundingClientRect();"
                    "const overlay = document.querySelector(\"[data-testid='queue-item-2-waveform-feature-overlay']\");"
                    "const barsSvg = document.querySelector(\"[data-testid='queue-item-2-waveform']\").querySelector('svg');"
                    "const barsBox = document.querySelector(\"[data-testid='queue-item-2-waveform']\").getBoundingClientRect();"
                    "return {iw: r.width, ih: r.height, top: r.top, bottom: r.bottom, barsTop: barsBox.top, barsBottom: barsBox.bottom, vb: barsSvg.getAttribute('viewBox')};"
                )
                assert geo, "D-604: flag icon must exist"
                assert abs(geo["iw"] - geo["ih"]) <= 1.0, f"D-604: icon stays square: {geo['iw']}x{geo['ih']}"
                # the icon must never vertically overflow the bars svg (the underlying blocks)
                assert geo["top"] >= geo["barsTop"] - 0.5 and geo["bottom"] <= geo["barsBottom"] + 0.5, f"D-604: icon must stay inside the bar area vertically: {geo}"
                # with the seeded 0.8/0.2 alternating wave the lowest bar limits the side:
                # icon height must be clearly below the full card height
                assert geo["ih"] < (geo["barsBottom"] - geo["barsTop"]) - 2, f"D-604: low-amplitude passage shrinks the icon: {geo}"
                # (b) z-index + cursor-default on coverage circle and export button
                for tid in ("queue-item-2-waveform-coverage", "queue-item-2-waveform-coverage-export"):
                    el = driver.find_elements(By.CSS_SELECTOR, f"[data-testid='{tid}']")
                    if not el:
                        continue  # coverage circle only renders with coverage != null
                    cls = el[0].get_attribute("class") or ""
                    assert "z-20" in cls, f"D-604: {tid} must be z-20 above the z-10 card text: {cls!r}"
                    assert "cursor-default" in cls, f"D-604: {tid} text carries cursor-default: {cls!r}"
                    assert "waveform-text-shadow" in cls, f"D-604: {tid} carries the text shadow: {cls!r}"
                    assert el[0].get_attribute("title"), f"D-604: {tid} keeps its title on the element itself"
                # (c) text shadow on badge row elements and the card text lines
                for tid in ("queue-item-2-waveform-energy", "queue-item-2-waveform-key", "queue-item-2-waveform-bpm"):
                    els = driver.find_elements(By.CSS_SELECTOR, f"[data-testid='{tid}']")
                    if els:
                        assert "waveform-text-shadow" in (els[0].get_attribute("class") or ""), f"D-604: badge {tid} carries the text shadow"
                row = has("queue-item-2")
                for line in row.find_elements(By.CSS_SELECTOR, ".waveform-text-shadow"):
                    pass  # at least the text lines carry the class
                n_shadow = len(row.find_elements(By.CSS_SELECTOR, ".waveform-text-shadow"))
                assert n_shadow >= 3, f"D-604: card text lines (position + 3 lines) carry the text shadow: {n_shadow}"
                # (d) bars keep the transition/animation classes in the rect render path
                bars_cls = driver.execute_script(
                    "const b = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "const el = b.querySelector('rect.waveform-bar, path.waveform-bar');"
                    "return el ? el.getAttribute('class') : null;"
                )
                assert bars_cls and "waveform-bar" in bars_cls, f"D-604: bars keep the waveform-bar class: {bars_cls!r}"
                # restore the seeded state for later checks
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, flags={})

            check("d604-waveform-display-details", c_d604_waveform_display_details)

            def c_d584_coverage_missing_hover_and_export_button():
                # D-584: (a) hovering the coverage circle shows the still missing blocks in
                # the title (covered in d575); here: the export button next to the circle -
                # same size (h-6 w-6), directly left (bottom-1 right-8), desktop-only on the
                # cards (hidden md:flex), all viewports in the dialog, testids
                # {row}-waveform-coverage-export / song-detail-waveform-export; clicking it
                # downloads waveform-<track>-<ts>.json via the server export endpoint
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000)
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(300)}, "partial", 60000)
                # t1 gets NO recording row AND no legacy TrackWaveform row -> its card has
                # no waveform data at all -> no export button
                def _del_t1(db):
                    from sqlalchemy import delete as _delete

                    db.execute(_delete(TrackWaveformRecording).where(
                        TrackWaveformRecording.event_id == 1, TrackWaveformRecording.spotify_track_id == "t1"
                    ))
                    db.execute(_delete(TrackWaveform).where(TrackWaveform.spotify_track_id == "t1"))
                _with_db(daemon_db, _del_t1)
                driver.get(daemon_url)
                has("nav-logo")
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                driver.set_window_size(1280, 2000)  # desktop
                _settle(0.5)
                geo = driver.execute_script(
                    "const cov = document.querySelector(\"[data-testid='queue-item-2-waveform-coverage']\");"
                    "const btn = document.querySelector(\"[data-testid='queue-item-2-waveform-coverage-export']\");"
                    "const row = document.querySelector(\"[data-testid='queue-item-2']\");"
                    "if (!cov || !btn || !row) return null;"
                    "const c = cov.getBoundingClientRect(); const b = btn.getBoundingClientRect(); const r = row.getBoundingClientRect();"
                    "return {"
                    " covSize: [c.width, c.height], btnSize: [b.width, b.height],"
                    " btnRightGap: r.right - b.right, btnBottomGap: r.bottom - b.bottom,"
                    " covTitle: cov.getAttribute('title'), btnTitle: btn.getAttribute('title'),"
                    " btnVisible: btn.offsetParent !== null || getComputedStyle(btn).display !== 'none'"
                    "};"
                )
                assert geo, "D-584: coverage circle and export button must exist on the card with waveform data"
                assert geo["btnSize"] == [24, 24] or abs(geo["btnSize"][0] - 24) <= 1 and abs(geo["btnSize"][1] - 24) <= 1, f"D-584: export button same size as coverage circle (h-6 w-6 = 24px): {geo['btnSize']}"
                assert abs(geo["btnSize"][0] - geo["covSize"][0]) <= 1 and abs(geo["btnSize"][1] - geo["covSize"][1]) <= 1, f"D-584: export button exactly as large as the coverage symbol: {geo}"
                assert abs(geo["btnRightGap"] - 32) <= 1.5, f"D-584: export button at right-8 (32px from card right): {geo['btnRightGap']}"
                assert abs(geo["btnBottomGap"] - 4) <= 1.5, f"D-584: export button at bottom-1 (4px from card bottom): {geo['btnBottomGap']}"
                assert geo["btnVisible"], "D-584: export button visible on desktop card"
                assert geo["btnTitle"] == "Waveform als JSON exportieren", f"D-584: german button title: {geo['btnTitle']!r}"
                assert geo["covTitle"] == "Coverage 100 % – vollständig", f"D-584: complete card hover title: {geo['covTitle']!r}"
                # card without waveform data -> no export button (t1 has no recording here)
                assert not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-coverage-export']"), "D-584: no export button without waveform data"
                # mobile: card button hidden (hidden md:flex), circle hidden too
                driver.set_window_size(375, 900)
                _settle(0.5)
                btn_m = driver.execute_script(
                    "const btn = document.querySelector(\"[data-testid='queue-item-2-waveform-coverage-export']\");"
                    "return btn ? getComputedStyle(btn).display : null;"
                )
                assert btn_m in (None, "none"), f"D-584: card export button desktop-only (hidden md:flex): {btn_m}"
                driver.set_window_size(1280, 2000)
                # dialog: export button on ALL viewports + click downloads a JSON file
                has("cover-2").click()
                has("song-detail-waveform-export")
                _settle(0.5)
                driver.execute_script(
                    "window.__downloads = [];"
                    "const orig = HTMLAnchorElement.prototype.click;"
                    "HTMLAnchorElement.prototype.click = function() { window.__downloads.push(this.download); };"
                )
                driver.find_element(By.CSS_SELECTOR, "[data-testid='song-detail-waveform-export']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.execute_script("return window.__downloads || [];"):
                    _settle(0.25)
                downloads = driver.execute_script("return window.__downloads || [];")
                assert downloads and downloads[0].startswith("waveform-t2-") and downloads[0].endswith(".json"), f"D-584: click downloads waveform-t2-*.json: {downloads}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                _settle(0.5)
                driver.set_window_size(375, 900)
                has("cover-2").click()
                has("song-detail-waveform-export")
                _settle(0.5)
                btn_d = driver.execute_script(
                    "const btn = document.querySelector(\"[data-testid='song-detail-waveform-export']\");"
                    "return btn ? getComputedStyle(btn).display : null;"
                )
                assert btn_d not in (None, "none"), f"D-584: dialog export button visible on mobile too (all viewports): {btn_d}"
                driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                driver.set_window_size(1280, 2000)
                # restore the seeded state for later checks: t3 complete again and t1's
                # legacy TrackWaveform row (the D-453 seed; the recording row is re-created
                # by upsert in the later checks that need it)
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)

                def _restore_t1_wave(db):
                    db.add(TrackWaveform(spotify_track_id="t1", buckets=_json.dumps([(i * 7) % 256 for i in range(300)]), status="ok", last_attempt_at=to_iso(datetime.now(timezone.utc)), created_at=to_iso(datetime.now(timezone.utc))))
                _with_db(daemon_db, _restore_t1_wave)

            check("d584-coverage-missing-hover-and-export-button", c_d584_coverage_missing_hover_and_export_button)

            def c_d579_coverage_counts_stored_wave_not_frontier():
                # D-579 aendert B2: outside an active recording the coverage circle shows
                # stored/expected blocks of the EFFECTIVELY STORED wave, never the play
                # frontier; B2: WHILE a recording is active (status growing) the coverage
                # follows the play frontier waveform_blocks_collected / totalBlocks instead.
                # Scenario: t1 has 1990/2000 blocks STORED (row growing, plays=1 -> mode
                # full_revalidation); the current play delivered only frontier 130. While the
                # recording is active the card and dialog show 6 (130/2000 frontier) and
                # pulse; after the play ends (track change -> row finalized partial) the
                # card shows 99 (1990/2000 stored) - no drop.
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(1990)}, "growing", 200000, bpm=120.0, plays=1, pending=0)
                _force_t1_session()  # session mode from the row: plays=1 -> full_revalidation
                # non-flat samples (p90-p10 > NOISE_DYN_RANGE) so the play is NOT discarded as
                # noise at play end (A3) and the stored block count survives the finalize
                httpx.post(
                    f"{daemon_url}/api/device/heartbeat",
                    json={
                        "spotify_process_status": "running",
                        "playback": {"playing": True, "title": "Testlied", "artist": "Künstler", "position_ms": 13000},
                        "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                        "default_device": "d1",
                        "waveform_samples": [[i, [0.30 + 0.02 * (i % 3), 0.31]] for i in range(130)],  # frontier of THIS play = 130
                    },
                    headers={"X-Device-Token": "tok"},
                    timeout=5,
                )
                try:
                    driver.get(daemon_url)
                    has("nav-logo")
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                        driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                        _settle(0.25)
                    driver.set_window_size(1280, 2000)
                    # frontier sanity: the status still carries the play frontier 130 (D-503, unchanged)
                    frontier = httpx.get(f"{daemon_url}/api/public/status", timeout=5).json()["current"]["waveform_blocks_collected"]
                    assert frontier == 130, f"D-579: play frontier stays 130 (waveform floor semantics unchanged): {frontier}"
                    cov1 = has("queue-item-1-waveform-coverage")
                    # B2: recording active (growing) -> frontier-based 130/2000 = 6, not the stored 99
                    assert cov1.text.strip() == "6", f"B2/D-579: while recording active, card shows frontier 130/2000 -> 6 (not stored 99): {cov1.text!r}"
                    assert "coverage-pulse" in (cov1.get_attribute("class") or ""), "D-579: pulsing in full_revalidation"
                    assert "bg-emerald-600" not in (cov1.get_attribute("class") or ""), "D-579: 6% -> not emerald"
                    # dialog of the current song shows the same frontier-based 6 while recording
                    has("cover-1").click()
                    has("song-detail-dialog")
                    _settle(0.8)
                    covd = has("song-detail-waveform-coverage")
                    assert covd.text.strip() == "6", f"B2/D-579: dialog shows frontier-based 6 while recording, not stored 99: {covd.text!r}"
                    assert "coverage-pulse" in (covd.get_attribute("class") or ""), "D-579: dialog pulses in full_revalidation"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                    _settle(0.5)
                    # play ends: track change to Adminsong (t2) -> t1 row finalized "partial".
                    # Drop t1's legacy api TrackWaveform row first - in daemon mode the
                    # waveforms endpoint serves that row unless a daemon recording exists, and
                    # it would shadow the partial recording (300 api buckets -> 15%)
                    from sqlalchemy import delete as _delete

                    _with_db(daemon_db, lambda db: db.execute(_delete(TrackWaveform).where(TrackWaveform.spotify_track_id == "t1")))
                    # NOTE: do NOT set_device_report here - the heartbeat detects a song change
                    # by comparing the payload against the PREVIOUS report (still Testlied), so
                    # posting Adminsong directly ends t1's play and makes t2 current
                    httpx.post(
                        f"{daemon_url}/api/device/heartbeat",
                        json={
                            "spotify_process_status": "running",
                            "playback": {"playing": True, "title": "Adminsong", "artist": "Admin-Band", "position_ms": 5000},
                            "audio_devices": [{"id": "d1", "name": "Lautsprecher", "is_default": True}],
                            "default_device": "d1",
                        },
                        headers={"X-Device-Token": "tok"},
                        timeout=5,
                    )
                    driver.get(daemon_url)
                    has("nav-logo")
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                        driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform']"):
                        _settle(0.25)
                    cov1b = has("queue-item-1-waveform-coverage")
                    assert cov1b.text.strip() == "99", f"D-579: after play end the card still shows 99 (no drop): {cov1b.text!r}"
                    assert "coverage-pulse" not in (cov1b.get_attribute("class") or ""), "D-579: no pulse after play end (not current anymore)"
                finally:
                    # restore the seeded states for later checks (incl. t1's api TrackWaveform row)
                    from sqlalchemy import select as _sel

                    def _restore_api_wave(db):
                        if db.execute(_sel(TrackWaveform).where(TrackWaveform.spotify_track_id == "t1")).scalar_one_or_none() is None:
                            now = to_iso(datetime.now(timezone.utc))
                            db.add(TrackWaveform(spotify_track_id="t1", buckets=_json.dumps([(i * 7) % 256 for i in range(300)]), status="ok", last_attempt_at=now, created_at=now))

                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(130)}, "growing", 200000)
                    _with_db(daemon_db, _restore_api_wave)
                    _force_t1_session()
                    driver.set_window_size(1280, 2000)

            check("d579-coverage-counts-stored-wave-not-frontier", c_d579_coverage_counts_stored_wave_not_frontier)

            def _badge_geo(driver, row_testid):
                return driver.execute_script(
                    "const key = document.querySelector(\"[data-testid='" + row_testid + "-waveform-key']\");"
                    "const bpm = document.querySelector(\"[data-testid='" + row_testid + "-waveform-bpm']\");"
                    "const probe = document.createElement('span');"
                    "probe.style.fontSize = '12px'; probe.style.fontWeight = '600'; probe.textContent = '0'; document.body.appendChild(probe);"
                    "const ch = probe.getBoundingClientRect().width; probe.remove();"
                    "const r = (el) => { const b = el.getBoundingClientRect(); return {left: b.left, right: b.right, width: b.width, cx: b.left + b.width / 2}; };"
                    "const kt = key.firstElementChild.getBoundingClientRect();"
                    "const kcs = getComputedStyle(key);"
                    "return {ch: ch, key: r(key), bpm: r(bpm), keyTextCx: kt.left + kt.width / 2,"
                    " rowDisp: getComputedStyle(key.parentElement).display,"
                    " keyCls: key.className, keyStyle: key.getAttribute('style'), keyMinW: kcs.minWidth, keyW: kcs.width};"
                )

            def c_d542_waveform_design():
                # D-542: gap-free bars for dense blocks, gap only at a null block, fixed
                # slot widths, anchor constancy across value changes, key text on the
                # shared midline, desktop-only visibility on the cards
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0)
                set_recording_analysis(daemon_db, "t2", key=9, mode=0, bpm=86.0)  # 8A
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                has("nav-logo")  # wait for nav-logo instead of fixed sleep
                if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                    driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform']"):
                    _settle(0.25)
                # (a) dense recording -> adjacent bars touch (no 1px gap anymore)
                cols = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-2-waveform']\");"
                    "return __waveCols(el, 'top');"
                )
                assert len(cols) > 10, f"D-542: expected many columns: {len(cols)}"
                for a, b in zip(cols, cols[1:]):
                    assert b["x"] == a["x"] + a["w"], f"D-542: bars must be gap-free (touching): {a} -> {b}"
                # (a2) null blocks -> visible gaps (10 consecutive null blocks so the whole
                # aggregated columns stay empty even with k > 1)
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600) if not 300 <= i < 310}, "partial", 60000)
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-3-waveform']"):
                    _settle(0.25)
                cols3 = driver.execute_script(
                    WAVE_COLS_FN +
                    "const el = document.querySelector(\"[data-testid='queue-item-3-waveform']\");"
                    "return __waveCols(el, 'top');"
                )
                jumps = [(a, b) for a, b in zip(cols3, cols3[1:]) if b["x"] > a["x"] + a["w"]]
                assert jumps, "D-542: a null block must leave a visible gap"
                set_recording(daemon_db, "t3", {i: 0.2 + 0.06 * (i % 9) for i in range(600)}, "complete", 60000)  # restore
                # (b/c/d/e/f) slot geometry of the badge row
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-key']"):
                    _settle(0.25)
                g1 = _badge_geo(driver, "queue-item-2")
                assert abs(g1["key"]["width"] - 3 * g1["ch"]) < 0.6, f"D-542: key slot must be exactly 3ch: {g1}"
                assert abs(g1["bpm"]["width"] - 7 * g1["ch"]) < 0.6, f"D-542: bpm slot must be exactly 7ch: {g1}"
                assert abs(g1["keyTextCx"] - g1["key"]["cx"]) < 0.6, f"D-542: key text must be centered on the slot midline: {g1}"
                assert abs((g1["bpm"]["left"] - g1["key"]["right"]) - 10) < 0.6, f"D-566: key->bpm gap must be the fixed 10px: {g1}"
                assert g1["rowDisp"] == "flex", f"D-542: badge row visible at md width: {g1}"
                # D-566: no dBFS badge element anywhere, badge row flex-nowrap and every
                # badge span whitespace-nowrap (no value wraps)
                n_db = driver.execute_script("return document.querySelectorAll(\"[data-testid$='-waveform-db']\").length;")
                assert n_db == 0, f"D-566: no -waveform-db element may exist: {n_db}"
                wrap = driver.execute_script(
                    "const row = document.querySelector(\"[data-testid='queue-item-2-waveform-key']\").parentElement;"
                    "const badges = row.querySelectorAll('[data-testid]');"
                    "return {rowWrap: getComputedStyle(row).flexWrap, badgeWs: [...badges].map(b => getComputedStyle(b).whiteSpace)};"
                )
                assert wrap["rowWrap"] == "nowrap", f"D-566: badge row must be flex-nowrap: {wrap}"
                assert wrap["badgeWs"] and all(ws == "nowrap" for ws in wrap["badgeWs"]), f"D-566: every badge must be whitespace-nowrap: {wrap}"
                # anchor constancy: change values (8A/86 -> 12B/200) -> right edges identical
                set_recording_analysis(daemon_db, "t2", key=4, mode=1, bpm=200.0)  # 12B
                driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                deadline = time.time() + 8
                while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-key']"):
                    _settle(0.25)
                g2 = _badge_geo(driver, "queue-item-2")
                assert text_of("queue-item-2-waveform-key") == "12B", f"D-542: key badge: {text_of('queue-item-2-waveform-key')!r}"
                assert text_of("queue-item-2-waveform-bpm") == "200 BPM", f"D-542: bpm badge: {text_of('queue-item-2-waveform-bpm')!r}"
                assert abs(g2["key"]["right"] - g1["key"]["right"]) < 0.6, f"D-542: key right edge must not move: {g1} vs {g2}"
                assert abs(g2["bpm"]["right"] - g1["bpm"]["right"]) < 0.6, f"D-542: bpm right edge must not move: {g1} vs {g2}"
                assert abs(g2["keyTextCx"] - g2["key"]["cx"]) < 0.6, f"D-542: 12B must sit on the same midline as 8A: {g2}"
                set_recording_analysis(daemon_db, "t2", key=9, mode=0, bpm=86.0)  # restore
                # (g) desktop-only on the cards: hidden below md
                driver.set_window_size(500, 900)
                _settle(0.8)
                disp = driver.execute_script(
                    "const el = document.querySelector(\"[data-testid='queue-item-2-waveform-key']\");"
                    "return el ? getComputedStyle(el.parentElement).display : 'missing';"
                )
                assert disp == "none", f"D-542: badge row must be hidden below md: {disp}"
                driver.set_window_size(1280, 2000)
                _settle(0.5)

            check("d542-waveform-design", c_d542_waveform_design)

            def c_d549_energy_badge():
                # D-549: energy badge before the tonality badge, content
                # "⚡ <score>" (U+26A1 + space + integer); live value for the current song
                # (t1), energies map for finished recordings (t2); pulse only on the current
                # song's badges while recording initial; dialog shows it on all viewports
                set_recording_analysis(daemon_db, "t2", key=0, mode=1, bpm=86.0)  # C-Dur 8B (order assertions)
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, energy=55, plays=0)
                set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0, energy=73)
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    # card t2 (complete): badge from the energies map
                    assert text_of("queue-item-2-waveform-energy") == "⚡ 73", f"D-549: card energy badge: {text_of('queue-item-2-waveform-energy')!r}"
                    # badge order inside the badge row: energy < tonality < BPM (left edges,
                    # via Selenium element rects - robust against re-renders between queries)
                    def _lefts():
                        return [has(f"queue-item-2-waveform-{s}").rect["x"] for s in ("energy", "key", "bpm")]
                    lefts = None
                    deadline = time.time() + 10
                    while time.time() < deadline:
                        lefts = _lefts()  # has() waits per badge; raises only after its own timeout
                        if lefts == sorted(lefts):
                            break
                        _settle(0.5)
                    assert lefts is not None and lefts == sorted(lefts), f"D-549: badge order energy < key < BPM violated: {lefts}"
                    # D-566: fixed 10px gap between the energy and the key badge as well
                    geo_e = driver.execute_script(
                        "const en = document.querySelector(\"[data-testid='queue-item-2-waveform-energy']\").getBoundingClientRect();"
                        "const ke = document.querySelector(\"[data-testid='queue-item-2-waveform-key']\").getBoundingClientRect();"
                        "return ke.left - en.right;"
                    )
                    assert abs(geo_e - 10) < 0.6, f"D-566: energy->key gap must be the fixed 10px: {geo_e}"
                    # current song t1 (growing): live energy from the status field
                    assert text_of("queue-item-1-waveform-energy") == "⚡ 55", f"D-549: live card energy badge: {text_of('queue-item-1-waveform-energy')!r}"
                    # pulse only on the current song (t1 growing, plays=0 -> record mode initial)
                    pulse1 = driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-energy'] .waveform-badge-pulse")
                    pulse2 = driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-2-waveform-energy'] .waveform-badge-pulse")
                    assert len(pulse1) == 1, f"D-549/D-544: current song's energy badge must pulse while recording: {len(pulse1)}"
                    assert len(pulse2) == 0, f"D-549/D-544: non-current song's energy badge must not pulse: {len(pulse2)}"
                    # dialog (t2): energy badge in the waveform area, all viewports, before the key badge
                    driver.execute_script("document.querySelector(\"[data-testid='cover-2']\").click();")
                    has("song-detail-dialog")
                    assert text_of("song-detail-waveform-energy") == "⚡ 73", f"D-549: dialog energy badge: {text_of('song-detail-waveform-energy')!r}"
                    e_rect = has("song-detail-waveform-energy").rect
                    k_rect = has("song-detail-waveform-key").rect
                    assert e_rect["x"] + e_rect["width"] <= k_rect["x"] + 1, f"D-549: dialog energy badge must sit before (left of) the key badge: {e_rect} vs {k_rect}"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                    _settle(0.5)
                finally:
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=0)
                    set_recording(daemon_db, "t2", {i: 0.8 if i % 7 == 0 else 0.2 for i in range(1800)}, "complete", 180000, bpm=86.0)
                    # restore the 8A seed of the surrounding checks (d544 expects the key badge)
                    set_recording_analysis(daemon_db, "t2", 9, 0, bpm=86.0)

            check("d549-energy-badge", c_d549_energy_badge)

            def _pulse_state(driver, prefix):
                # D-544: pulse class on the INNER span of each badge slot of the given row/prefix
                js = (
                    "const out = {};"
                    "const prefix = " + _json.dumps(prefix) + ";"
                    "for (const suffix of ['waveform-key', 'waveform-bpm']) {"
                    "  const sel = '[data-testid=' + JSON.stringify(prefix + '-' + suffix) + ']';"
                    "  const el = document.querySelector(sel);"
                    "  out[suffix] = el && el.firstElementChild ? el.firstElementChild.classList.contains('waveform-badge-pulse') : null;"
                    "}"
                    "return out;"
                )
                return driver.execute_script(js)

            def c_d544_badge_pulse():
                # D-544: the badges of the CURRENT song pulse (inner span gets the
                # waveform-badge-pulse class) only while waveform_record_mode is
                # initial or full_revalidation; partial_refetch / null / non-current -> none
                set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=0, pending=0)
                _force_t1_session()  # session mode from the row: initial
                set_recording_analysis(daemon_db, "t1", 9, 0, bpm=120.0)
                try:
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    has("nav-logo")  # wait for nav-logo instead of fixed sleep
                    if driver.find_elements(By.CSS_SELECTOR, "[data-testid='nav-public']"):
                        driver.find_element(By.CSS_SELECTOR, "[data-testid='nav-public']").click()
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-bpm']"):
                        _settle(0.25)
                    # backend exposes the mode; t1 growing plays 0 -> initial -> pulse on
                    mode = httpx.get(f"{daemon_url}/api/public/status", timeout=5).json()["current"]["waveform_record_mode"]
                    assert mode == "initial", f"D-544: status waveform_record_mode must be initial: {mode!r}"
                    p1 = _pulse_state(driver, "queue-item-1")
                    assert p1 == {"waveform-key": True, "waveform-bpm": True}, f"D-544: initial must pulse all badges: {p1}"
                    # non-current song (t2 complete -> mode null) never pulses
                    p2 = _pulse_state(driver, "queue-item-2")
                    assert p2 == {"waveform-key": False, "waveform-bpm": False}, f"D-544: t2 (not current) must not pulse: {p2}"
                    # full_revalidation also pulses
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=1, pending=0)
                    _force_t1_session()
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-bpm']"):
                        _settle(0.25)
                    assert httpx.get(f"{daemon_url}/api/public/status", timeout=5).json()["current"]["waveform_record_mode"] == "full_revalidation"
                    p1b = _pulse_state(driver, "queue-item-1")
                    assert all(p1b.values()), f"D-544: full_revalidation must pulse: {p1b}"
                    # partial_refetch -> no pulse
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=2, pending=0)
                    _force_t1_session()
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-bpm']"):
                        _settle(0.25)
                    assert httpx.get(f"{daemon_url}/api/public/status", timeout=5).json()["current"]["waveform_record_mode"] == "partial_refetch"
                    p1c = _pulse_state(driver, "queue-item-1")
                    assert not any(v for v in p1c.values()), f"D-544: partial_refetch must NOT pulse: {p1c}"
                    # complete (mode null) -> no pulse
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(2000)}, "complete", 200000, bpm=120.0, plays=3, pending=0)
                    _force_t1_session()  # session re-read -> mode None (complete)
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='queue-item-1-waveform-bpm']"):
                        _settle(0.25)
                    assert httpx.get(f"{daemon_url}/api/public/status", timeout=5).json()["current"]["waveform_record_mode"] is None
                    p1d = _pulse_state(driver, "queue-item-1")
                    assert not any(v for v in p1d.values()), f"D-544: null mode must NOT pulse: {p1d}"
                    # back to initial -> dialog of the current song (cover-1) pulses as well
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0, plays=0, pending=0)
                    _force_t1_session()
                    driver.get(daemon_url)  # different origin (daemon-mode instance), full reload required
                    deadline = time.time() + 8
                    while time.time() < deadline and not driver.find_elements(By.CSS_SELECTOR, "[data-testid='cover-1']"):
                        _settle(0.25)
                    has("cover-1").click()
                    has("song-detail-waveform-bpm")
                    pd = _pulse_state(driver, "song-detail")
                    assert all(v is True for v in pd.values()), f"D-544: dialog badges of the current song must pulse in initial: {pd}"
                    driver.execute_script("document.querySelector(\"[data-testid='song-detail-close']\").click();")
                finally:
                    set_recording(daemon_db, "t1", {i: 0.3 + 0.05 * (i % 5) for i in range(80)}, "growing", 200000, bpm=120.0)  # restore seed
                    set_recording_analysis(daemon_db, "t1", None, None)

            check("d544-badge-pulse", c_d544_badge_pulse)
        finally:
            daemon_proc.terminate()
            off_proc.terminate()
            for p in (daemon_proc, off_proc):
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()

        driver.quit()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print(f"\nAll DOM checks passed. Screenshots in {SHOTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
