"""Heartbeat to the app at an adaptive interval (ANF-107, NFR-006).

POST /api/device/heartbeat with Bearer device token. The payload is split:
light beats carry only spotify_process_status and playback; the heavy fields
(audio_devices, default_device, listener_address) are sent every 30th beat,
on listener-address change, or when the backend answers HTTP 409 with code
"heavy_payload_requested". State changes (playing/title/artist) trigger an
immediate extra beat, throttled to at most one beat per 250 ms.

D-502: the beat interval adapts to the state - 0.5 s while playing AND a
waveform recording is requested, the configured heartbeat_interval_sec
(default 1 s) while playing, 5 s when idle.

D-501: after every control.get_state() with a position the loop sets the capture
anchor (position_ms, monotonic_ts) and invalidates it on playing/track changes,
so the capture thread can interpolate block positions without calling
get_state() per block.

D-538: output latency compensation of the waveform block mapping - the platform
provider (devices.default_output_latency) estimates the current default sink's
latency, the configured surcharge waveform_latency_compensation_ms is added, and
the effective value is applied to the capture (set_output_latency_ms) once at start,
on every default-sink change at a heavy beat, and once per play start.

D-591: communication protocol v2. The backend's waveform_record_requested is now a
structured object {action: start|stop, spotify_track_id, duration_ms, scope:
full|partial, missing_blocks?, warmup: warm|cold, analysis: {features, bpm, key}};
the legacy "mode" string is still accepted (and still sent by the backend in
parallel for one minor version - old daemons keep working). waveform_samples are
sent on EVERY beat while a track plays (no request gate in the daemon anymore; the
backend discards samples without an active session, D-592). Each beat additionally
carries waveform_events - the list of events since the last beat: a position entry
plus track_change/pause/play/shuffle/loop state changes. Downward compatible:
missing fields fall back to the old behavior.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time

import httpx

from ..version import get_version

logger = logging.getLogger(__name__)


HEAVY_BEAT_EVERY = 30


MIN_IMMEDIATE_BEAT_GAP_SEC = 0.25


HEARTBEAT_RECORDING_SEC = 0.5


HEARTBEAT_IDLE_SEC = 5.0


def lan_ip() -> str:
    """Best-effort LAN address of this machine (loopback-only fallback)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.1)
        sock.connect(("192.168.255.255", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _safe(fn, fallback):
    try:
        return fn()
    except Exception as exc:
        logger.warning("heartbeat component failed: %s", exc)
        return fallback


def build_payload(config, control, devices, process_status: str, include_heavy: bool, playback: dict | None = None, log_entries: list | None = None, waveform_samples: list | None = None, waveform_samples_prev: list | None = None, loopback_available: bool | None = None, analysis: dict | None = None, final_analysis: dict | None = None, feature_flags: list | None = None, position_ts: float | None = None, rtt_ms: float | None = None, offset_ms: float | None = None, get_state_ms: float | None = None, waveform_events: list | None = None, plugin_status: list | None = None) -> dict:
    """Light payload always; heavy fields only when include_heavy is set.
    MOD-130: the optional "log" field carries daemon log entries (max 100).
    D-471/D-484: the optional "waveform_samples" field carries (block_index, [l, r])
    stereo pairs since the last waveform_ack. D-591: the field is present whenever a
    track plays and there is something to send - the request gate moved to the backend
    (D-592); without playing the daemon stays silent about waveforms. D-545: the
    optional "waveform_samples_prev" field carries the previous track's pending samples
    (same list format) - present exactly when the prev buffer is not empty, INDEPENDENT
    of recording_active/playing, resent on every beat until the backend answers
    waveform_ack_prev. D-519/D-524: the optional "analysis" dict carries ONLY the
    evaluated values track_key (0..11) / track_mode (0/1) / bpm - never PCM or spectral
    data; "final_analysis" carries the same evaluated values recomputed from the FULL
    song accumulation, sent once with the beat that observes the track change/stop.
    D-569: the optional "feature_flags" field carries (block_index, [flag, ...]) pairs
    since the last waveform_ack - only the evaluated flag names
    (zaag/triplet_kick/reverse_bass/metal_wall), never PCM or spectral data; absent for
    old backends (downward compatible). D-591: the optional "waveform_events" field
    carries the event list since the last beat (position/track_change/pause/play/
    shuffle/loop) - present whenever the list is non-empty, independent of recording."""
    if playback is None:
        playback = _safe(control.get_state, {"playing": False, "error": "unavailable"})
    payload = {
        "spotify_process_status": process_status,
        "playback": playback,
        "daemon_version": get_version(),  # D-500: every beat carries the daemon version (V-01)
    }
    if log_entries:
        payload["log"] = log_entries
    if waveform_samples:
        payload["waveform_samples"] = waveform_samples
    if waveform_samples_prev:
        payload["waveform_samples_prev"] = waveform_samples_prev  # D-545: previous track's end blocks
    if waveform_events:
        payload["waveform_events"] = waveform_events  # D-591: events since the last beat
    if feature_flags:
        payload["feature_flags"] = [[int(i), [str(f) for f in fl]] for i, fl in feature_flags]  # D-569
    if isinstance(analysis, dict):
        if analysis.get("track_key") is not None:
            payload["track_key"] = int(analysis["track_key"])
        if analysis.get("track_mode") is not None:
            payload["track_mode"] = int(analysis["track_mode"])
        if analysis.get("bpm") is not None:
            payload["bpm"] = float(analysis["bpm"])
    if isinstance(final_analysis, dict):
        fa = {}
        if final_analysis.get("track_key") is not None:
            fa["track_key"] = int(final_analysis["track_key"])
        if final_analysis.get("track_mode") is not None:
            fa["track_mode"] = int(final_analysis["track_mode"])
        if final_analysis.get("bpm") is not None:
            fa["bpm"] = float(final_analysis["bpm"])
        if fa:
            payload["final_analysis"] = fa  # D-524: end-of-song values, evaluated only
    # D-525: duration of the control.get_state() call - the position value was observed
    # DURING that call (on Linux a subprocess chain with 100-500 ms latency), so the full
    # call duration is part of the end-to-end latency chain daemon-observation -> frontend
    if get_state_ms is not None:
        payload["get_state_ms"] = float(get_state_ms)
    # D-521: latency measurement - position_ts is the daemon wall clock right AFTER
    # control.get_state() returned (the position observation time); rtt_ms/offset_ms
    # come from the previous beat's response (server_time) and let the backend compute
    # the transport delay per beat
    if position_ts is not None:
        payload["position_ts"] = float(position_ts)
    if rtt_ms is not None:
        payload["rtt_ms"] = float(rtt_ms)
    if offset_ms is not None:
        payload["offset_ms"] = float(offset_ms)
    if include_heavy:
        audio_devices = _safe(devices.list_devices, [])
        payload["listener_address"] = f"{lan_ip()}:{config.listener_port}"
        payload["audio_devices"] = audio_devices
        payload["default_device"] = next((d["id"] for d in audio_devices if d.get("is_default")), None)
        if loopback_available is not None:
            payload["loopback_available"] = bool(loopback_available)
    if plugin_status:
        # PLG-ANF-008: plugin status rides the heartbeat (hook heartbeat.field, byte-limited)
        payload["plugin_status"] = plugin_status
    return payload

