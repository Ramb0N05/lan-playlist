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

from .version import get_version

logger = logging.getLogger(__name__)

HEAVY_BEAT_EVERY = 30
MIN_IMMEDIATE_BEAT_GAP_SEC = 0.25
# D-502: adaptive heartbeat interval - 0.5 s while playing AND a waveform recording
# is requested, the configured heartbeat_interval_sec while playing, 5 s when idle
HEARTBEAT_RECORDING_SEC = 0.5
HEARTBEAT_IDLE_SEC = 5.0


# D-516: one persistent httpx.AsyncClient per process (keep-alive) for the heartbeat
# instead of a new client per beat; closed on shutdown via close_http_client()
_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=10.0)
    return _http_client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None:
        await _http_client.aclose()
        _http_client = None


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


async def send_heartbeat(
    config,
    control,
    devices,
    process_status: str,
    include_heavy: bool = True,
    playback: dict | None = None,
    log_entries: list | None = None,
    waveform_samples: list | None = None,
    waveform_samples_prev: list | None = None,
    loopback_available: bool | None = None,
    analysis: dict | None = None,
    final_analysis: dict | None = None,
    feature_flags: list | None = None,
    position_ts: float | None = None,
    rtt_ms: float | None = None,
    offset_ms: float | None = None,
    get_state_ms: float | None = None,
    waveform_events: list | None = None,
    plugin_status: list | None = None,
) -> dict:
    payload = build_payload(config, control, devices, process_status, include_heavy, playback, log_entries, waveform_samples, waveform_samples_prev, loopback_available, analysis, final_analysis, feature_flags, position_ts, rtt_ms, offset_ms, get_state_ms, waveform_events, plugin_status=plugin_status)
    client = get_http_client()  # D-516: persistent client (keep-alive), not one per beat
    response = await client.post(
        f"{config.app_url}/api/device/heartbeat",
        json=payload,
        headers={"X-Device-Token": config.device_token},
    )
    if response.status_code == 409:
        # backend asks for the heavy payload on the next beat
        try:
            return response.json()
        except Exception:
            return {"error": {"code": "http_409", "message": "HTTP 409"}}
    response.raise_for_status()
    return response.json()


async def heartbeat_loop(config, control, devices, get_status, send=None, sleep=None, monotonic=None, log_buffer=None, capture=None, latency_probe=None, plugin_host=None) -> None:
    """Send a heartbeat every heartbeat_interval_sec; immediate (throttled) extra
    beat on playing/title/artist change. `send`, `sleep` and `monotonic` are
    injectable for tests. MOD-130: when a log_buffer is given, each beat carries
    the daemon log entries since the backend's last log_ack; a "log_ack" in the
    response confirms and deletes them in the buffer. D-471: when a capture is
    given, each beat carries the waveform samples since the last waveform_ack
    (only while the backend requested recording and a track is playing - otherwise
    no waveform data at all), a "waveform_ack" in the response confirms the highest
    acked block index and deletes the samples locally, and a "waveform_record_requested"
    starts the capture. D-545: on a track change the pending samples move into the prev
    buffer and are sent as "waveform_samples_prev" on every beat until the response
    answers "waveform_ack_prev" (which empties only the prev buffer). D-591: protocol
    v2 - waveform_samples are transported on every beat while a track plays (no
    request gate in the daemon), the waveform_record_requested response is a
    structured object (action start|stop, scope full|partial, warmup, analysis flags;
    the legacy "mode" string is still accepted), and every beat carries
    waveform_events (position/track_change/pause/play/shuffle/loop since the last
    beat) for the live display."""
    send = send or send_heartbeat
    sleep = sleep or asyncio.sleep
    monotonic = monotonic or time.monotonic
    configured_interval = float(config.heartbeat_interval_sec)
    last_log_ack = 0
    last_waveform_ack = -1
    last_wf_request_track: str | None = None
    wf_reset_key = None
    recording_active = False  # D-502: waveform_record_requested active in the last response
    beat_count = 0
    last_sent = monotonic() - configured_interval  # first beat goes out immediately
    last_key = None
    last_listener = None
    heavy_requested = False
    # D-521: latency measurement state - wall-clock timestamp of the last get_state()
    # (position observation) is sent with the beat; RTT + clock offset from the previous
    # beat's response (server_time) ride along on the next beat
    last_rtt_ms: float | None = None
    last_offset_ms: float | None = None
    final_analysis: dict | None = None  # D-524: set on the beat that observes a track change
    # D-538: output latency compensation of the waveform block mapping. The effective
    # value = auto-estimated default-sink latency (platform provider default_output_latency)
    # + configured surcharge waveform_latency_compensation_ms; applied to the capture once at
    # start, on every default-sink change at a heavy beat, and once per play start
    latency_surcharge_ms = float(getattr(config, "waveform_latency_compensation_ms", 0.0) or 0.0)
    last_default_sink: str | None = None
    last_effective_latency_ms: float | None = None
    # D-591: waveform event accumulation (events since the last SENT beat) + the
    # analysis-flag subset of the current record request (defaults = all on, the
    # behavior of old backends that send no analysis object)
    pending_events: list[dict] = []
    last_shuffle: bool | None = None
    last_loop: str | None = None
    analysis_flags = {"features": True, "bpm": True, "key": True}
    # D-610 (P4): real loopback latency measured by the latency probe - at daemon start
    # (measure_start) and re-measured in the last 5 s before the song end; applied to
    # the tail drain at a stop/track change (ignoring the config correction there)
    measured_latency_ms: float | None = None
    last_wf_duration_ms = 0
    last_remeasure_key = None

    def _provider_latency_info():
        fn = getattr(devices, "default_output_latency", None)
        if fn is None:
            return None
        return _safe(fn, None)  # provider never raises; None = defined failure state

    # D-611 (P5): decision tree (first match wins, defaults for missing/invalid values) -
    # waveform_auto_latency true (default) AND a measured loopback latency available ->
    # effective = measured (neither the provider estimate nor the surcharge is added);
    # waveform_auto_latency false (or no measurement available) -> legacy: effective =
    # provider estimate + waveform_latency_compensation_ms
    auto_latency = bool(getattr(config, "waveform_auto_latency", True))

    def _apply_latency(info, default_sink, force_log: bool = False, changed_from=None) -> None:
        nonlocal last_default_sink, last_effective_latency_ms
        estimate = 0.0
        source = "none"
        details: dict = {}
        sink = default_sink
        if isinstance(info, dict):
            sink = info.get("sink", sink)
            try:
                estimate = float(info.get("estimate_ms") or 0.0)
            except (TypeError, ValueError):
                estimate = 0.0
            source = str(info.get("source") or "none")
            if isinstance(info.get("details"), dict):
                details = info["details"]
        if auto_latency and measured_latency_ms is not None:
            # D-611: auto mode - the measured real loopback latency REPLACES the correction
            # completely (estimate and surcharge are NOT added)
            effective = float(measured_latency_ms)
            mode = "auto"
            source = f"measured({latency_probe.mode})" if latency_probe is not None else "measured"
        else:
            effective = estimate + latency_surcharge_ms
            mode = "legacy"
        capture.set_output_latency_ms(effective)
        if force_log:
            logger.info(
                "waveform output latency: mode=%s sink=%s estimate_ms=%.2f source=%s surcharge_ms=%.2f effective_ms=%.2f measured_ms=%s details=%s",
                mode, sink, estimate, source, latency_surcharge_ms, effective,
                ("%.2f" % measured_latency_ms) if measured_latency_ms is not None else "none", details,
            )
        elif changed_from is not None:
            logger.info(
                "waveform output latency: default sink changed %s -> %s (mode=%s estimate_ms=%.2f source=%s surcharge_ms=%.2f effective_ms=%.2f)",
                changed_from, sink, mode, estimate, source, latency_surcharge_ms, effective,
            )
        elif last_effective_latency_ms is None or abs(effective - last_effective_latency_ms) > 1e-9:
            # play-start refresh: log only when the effective value changed since the last query
            logger.info(
                "waveform output latency updated: mode=%s effective_ms=%.2f sink=%s estimate_ms=%.2f source=%s surcharge_ms=%.2f",
                mode, effective, sink, estimate, source, latency_surcharge_ms,
            )
        last_default_sink = sink
        last_effective_latency_ms = effective

    if capture is not None and latency_probe is not None:
        # D-610: measure the real loopback latency once at daemon start (mode-dependent,
        # cached in latency_state.json and logged by the probe) - BEFORE the first
        # _apply_latency, so the start application can already use it (D-611 auto mode)
        measured_latency_ms = latency_probe.measure_start()
    if capture is not None:
        # D-538: one provider query at daemon start, applied and logged (sink, parsed
        # values, source, surcharge, effective value)
        _apply_latency(_provider_latency_info(), None, force_log=True)
    while True:
        now = monotonic()
        status = get_status()
        # D-525: measure the get_state() duration - the position was observed DURING the
        # call, so its latency is part of the chain daemon-observation -> frontend display
        _t0 = time.time()
        playback = _safe(control.get_state, {"playing": False, "error": "unavailable"})
        get_state_ms = (time.time() - _t0) * 1000.0
        position_ts = time.time()  # D-521: position observed right after get_state()
        key = (bool(playback.get("playing")), playback.get("title"), playback.get("artist"))
        track_changed = last_key is not None and key != last_key
        playing = bool(isinstance(playback, dict) and playback.get("playing"))
        # D-591: waveform event accumulation - state changes since the last SENT beat
        # are collected here and ride with the next beat as waveform_events (a beat
        # that is not sent keeps them pending); the position entry is added at send time
        if track_changed and last_key is not None:
            same_title = last_key[1] == playback.get("title") and last_key[2] == playback.get("artist")
            if same_title and last_key[0] and not playing:
                pending_events.append({"type": "pause", "title": playback.get("title"), "artist": playback.get("artist")})
            elif same_title and not last_key[0] and playing:
                pending_events.append({"type": "play", "title": playback.get("title"), "artist": playback.get("artist")})
            else:
                pending_events.append({"type": "track_change", "title": playback.get("title"), "artist": playback.get("artist"), "playing": playing})
        if isinstance(playback, dict):
            sh = playback.get("shuffle")
            lp = playback.get("loop")
            if sh is not None and sh != last_shuffle:
                pending_events.append({"type": "shuffle", "enabled": bool(sh)})
                last_shuffle = sh
            if lp is not None and lp != last_loop:
                pending_events.append({"type": "loop", "mode": str(lp)})
                last_loop = lp
        pos = playback.get("position_ms") if isinstance(playback, dict) else None  # D-591: also feeds the position event
        if capture is not None:
            # D-501: anchor handling - invalidate on playing/track change, then set a
            # fresh anchor from this get_state() (position present); the capture
            # thread interpolates block positions from it instead of calling
            # get_state() per block
            if track_changed:
                # D-524: the END values of the previous track (recomputed from the full
                # song accumulation) ride with THIS beat - reset_analysis() below would
                # discard the accumulation, so capture them first
                final_analysis = capture.final_analysis()
                if wf_reset_key != key:
                    # D-480: the old waveform_ack is a block index of the PREVIOUS track - reset it
                    last_waveform_ack = -1
                    # D-609 (aendert D-593): drain the tail with the OLD anchor FIRST - the
                    # stream stays open across the track change (the read gate is
                    # `playing`), and the drain reads at least the effective latency long,
                    # so the previous track's buffered end blocks are ingested with the OLD
                    # anchor basis and move into the prev buffer; only afterwards the anchor
                    # is invalidated and re-set from the new track's position below
                    # D-610: at the song end the MEASURED latency drives the drain duration
                    # (ignores the config correction there); fallback: effective latency
                    drain_fn = getattr(capture, "drain_tail", None)
                    if callable(drain_fn):
                        drain_ms = measured_latency_ms if measured_latency_ms is not None else capture.output_latency_ms()
                        drain_fn(latency_ms=drain_ms)
                    capture.take_pending_as_prev()
                    wf_reset_key = key
                capture.invalidate_anchor()
                capture.reset_analysis()  # D-519: no leakage of the previous track's key/BPM
            if pos is not None:
                # D-507: the anchor timestamp is taken AFTER get_state() completes -
                # on Linux that call is a subprocess chain with 100-500 ms latency, and
                # a timestamp from before it makes the interpolated block indices run
                # ahead at every anchor renewal (the ingest dedup then drops the
                # skipped indices -> periodic gaps in the beat rhythm)
                capture.set_anchor(pos, monotonic())
            # D-610 (P4): re-measure the real loopback latency in the last 5 s before the
            # song end (once per play) - active/hybrid/click re-measure, lazy/passive do
            # not; the new value is used at the song end (tail drain) and, with
            # waveform_auto_latency, as the effective latency (D-611)
            if (
                capture is not None and latency_probe is not None and playing
                and pos is not None and last_wf_duration_ms > 0 and key != last_remeasure_key
            ):
                re_ms = latency_probe.remeasure_before_song_end(pos, last_wf_duration_ms)
                if re_ms is not None:
                    measured_latency_ms = re_ms
                    last_remeasure_key = key
        # D-502: adaptive interval - 0.5 s while playing with an active recording
        # request, the configured interval while playing (replaces the old 1 s
        # playing stage, backwards compatible), 5 s when idle
        if capture is not None and playing:
            if last_key is None or track_changed:
                # D-538: once per PLAY START (before the stream opens via ensure_started)
                # refresh the provider estimate and apply it - one pactl query per play;
                # log only when the effective value changed since the last query
                _apply_latency(_provider_latency_info(), last_default_sink)
            # D-527: start the capture stream at PLAY START (not at the record request) and
            # keep it open - a warm loopback stream captures the leading blocks 0..k of the
            # play; transport stays gated on recording_active below
            capture.ensure_started()
        if capture is not None and recording_active and playing:
            interval = HEARTBEAT_RECORDING_SEC
        elif playing:
            interval = configured_interval
        else:
            interval = HEARTBEAT_IDLE_SEC
        poll = min(interval, MIN_IMMEDIATE_BEAT_GAP_SEC)
        # D-480/D-545/D-609: the ack reset + tail drain + prev split on a track change
        # moved UP into the track_changed block above (drain with the OLD anchor BEFORE
        # invalidate_anchor/set_anchor), so the tail blocks are mapped with the old basis
        scheduled = (now - last_sent) >= interval
        immediate = key != last_key and (now - last_sent) >= MIN_IMMEDIATE_BEAT_GAP_SEC
        if scheduled or immediate:
            listener = f"{lan_ip()}:{config.listener_port}"
            include_heavy = beat_count % HEAVY_BEAT_EVERY == 0 or listener != last_listener or heavy_requested
            if capture is not None and include_heavy:
                # D-538: at every heavy beat compare the payload's default device with the
                # last seen one; on change re-query the provider for the new sink, apply and
                # log the change (old -> new); unchanged device -> no query, no log
                audio_devs = _safe(devices.list_devices, [])
                current_default = next((d["id"] for d in audio_devs if d.get("is_default")), None)
                if current_default != last_default_sink:
                    _apply_latency(_provider_latency_info(), current_default, changed_from=last_default_sink)
            try:
                log_entries = log_buffer.entries_since(last_log_ack) if log_buffer is not None else None
                wf_kwargs: dict = {}
                if capture is not None:
                    capture.sync_playback(playback)
                    # D-591: transport while PLAYING (the request gate moved to the
                    # backend, D-592 - unrequested samples are discarded server-side);
                    # the capture itself runs from play start (warm stream, D-527)
                    wf_samples = capture.samples_since(last_waveform_ack) if playing else []
                    if wf_samples:
                        wf_kwargs["waveform_samples"] = wf_samples  # silent when empty (not playing -> no data)
                    # D-545: the previous track's pending samples ride with EVERY beat while
                    # the prev buffer is non-empty - independent of recording_active/playing
                    wf_prev = capture.prev_samples()
                    if wf_prev:
                        wf_kwargs["waveform_samples_prev"] = wf_prev
                    if recording_active and playing:
                        # D-519/D-591: transport ONLY the evaluated values (key/mode/bpm),
                        # filtered by the request's analysis flags (missing object -> all on,
                        # the old-backend behavior)
                        analysis = capture.analysis()
                        if isinstance(analysis, dict):
                            filtered = {}
                            if analysis_flags.get("key"):
                                if analysis.get("track_key") is not None:
                                    filtered["track_key"] = analysis["track_key"]
                                if analysis.get("track_mode") is not None:
                                    filtered["track_mode"] = analysis["track_mode"]
                            if analysis_flags.get("bpm") and analysis.get("bpm") is not None:
                                filtered["bpm"] = analysis["bpm"]
                            wf_kwargs["analysis"] = filtered
                        # D-569/D-591: transport ONLY the evaluated per-block feature flags
                        # (block_index, [flag, ...]) since the last waveform_ack; acked by
                        # the same waveform_ack as the samples; gated by the request's
                        # analysis.features flag (missing -> on)
                        if analysis_flags.get("features"):
                            flags_fn = getattr(capture, "flags_since", None)
                            wf_flags = flags_fn(last_waveform_ack) if callable(flags_fn) else []
                            if wf_flags:
                                wf_kwargs["feature_flags"] = wf_flags
                    if final_analysis is not None:
                        # D-524: end-of-song evaluated values with the change beat
                        wf_kwargs["final_analysis"] = final_analysis
                        final_analysis = None
                    if include_heavy:
                        wf_kwargs["loopback_available"] = capture.loopback_available
                # D-591: waveform_events - a position entry for this beat plus all state
                # changes accumulated since the last SENT beat; independent of recording
                wf_events = []
                if pos is not None:
                    wf_events.append({"type": "position", "position_ms": pos, "observed_ts": position_ts})
                wf_events.extend(pending_events)
                if wf_events:
                    wf_kwargs["waveform_events"] = wf_events
                # D-521: send the position observation timestamp + the previous beat's
                # RTT/clock offset so the backend can compute the per-beat transport delay
                sent_ts = time.time()
                lat_kwargs = {"position_ts": position_ts, "rtt_ms": last_rtt_ms, "offset_ms": last_offset_ms, "get_state_ms": get_state_ms}  # D-525
                # PLG-ANF-008: plugin status rides every beat when a plugin host is attached
                plg_kwargs = {"plugin_status": plugin_host.status()} if plugin_host is not None else {}
                if log_entries is not None:
                    result = await send(config, control, devices, status, include_heavy=include_heavy, playback=playback, log_entries=log_entries, **lat_kwargs, **wf_kwargs, **plg_kwargs)
                else:
                    result = await send(config, control, devices, status, include_heavy=include_heavy, playback=playback, **lat_kwargs, **wf_kwargs, **plg_kwargs)
                # D-521: RTT of this beat + clock offset (server_time vs daemon clock at
                # the response midpoint) - carried by the NEXT beat
                last_rtt_ms = (time.time() - sent_ts) * 1000.0
                server_time = result.get("server_time") if isinstance(result, dict) else None
                if server_time:
                    try:
                        from datetime import datetime

                        srv = datetime.fromisoformat(str(server_time).replace("Z", "+00:00")).timestamp()
                        last_offset_ms = (srv - (sent_ts + last_rtt_ms / 2000.0)) * 1000.0
                    except Exception:
                        pass
                err_code = (result.get("error") or {}).get("code") if isinstance(result, dict) else None
                heavy_requested = err_code == "heavy_payload_requested"
                if log_buffer is not None and isinstance(result, dict) and isinstance(result.get("log_ack"), int):
                    last_log_ack = result["log_ack"]
                    log_buffer.ack(last_log_ack)  # MOD-130: backend confirmed -> delete locally
                if capture is not None and isinstance(result, dict):
                    if isinstance(result.get("waveform_ack"), int):
                        last_waveform_ack = max(last_waveform_ack, result["waveform_ack"])
                        capture.ack(result["waveform_ack"])  # D-471: confirmed -> delete locally
                    if result.get("waveform_ack_prev"):
                        # D-545: the prev batch was confirmed - empty the prev buffer only;
                        # capture.ack() must NEVER see a prev index (a high prev index would
                        # delete the new track's not-yet-sent low indices from _pending)
                        capture.ack_prev()
                    if "waveform_record_requested" in result:
                        req = result["waveform_record_requested"]
                        # D-591: protocol v2 request object; a legacy request without
                        # "action" (only the old "mode" string) is treated as action
                        # "start" - old backends keep working unchanged
                        req_action = req.get("action") if isinstance(req, dict) else None
                        if req_action == "stop":
                            # D-591/D-592: the backend asks the daemon to stop recording
                            # (e.g. a silence/noise play or the session end) - transport of
                            # analysis/flags stops, samples keep flowing while playing
                            recording_active = False
                            capture.set_requested(False)
                        else:
                            recording_active = True  # D-502: drives the 0.5 s beat interval
                            req_track = req.get("spotify_track_id") if isinstance(req, dict) else None
                            # D-610: the request's duration_ms drives the "last 5 s before
                            # the song end" re-measurement window of the latency probe
                            try:
                                req_duration = float(req.get("duration_ms")) if isinstance(req, dict) else 0.0
                            except (TypeError, ValueError):
                                req_duration = 0.0
                            if req_duration > 0:
                                last_wf_duration_ms = req_duration
                            # D-497/D-591: scope "partial" (legacy: mode "partial_refetch")
                            # limits the capture to exactly the missing_blocks target set;
                            # every other scope/mode captures the whole track (target None)
                            req_mode = req.get("mode") if isinstance(req, dict) else None
                            req_scope = req.get("scope") if isinstance(req, dict) else None
                            if req_scope == "partial" or req_mode == "partial_refetch":
                                capture.set_target_blocks(req.get("missing_blocks") if isinstance(req, dict) else None)
                            else:
                                capture.set_target_blocks(None)
                            # D-591: granular analysis flags of the request; a request
                            # WITHOUT an analysis object (legacy mode-only request) resets
                            # to all-on - the old-backend behavior
                            if isinstance(req, dict) and isinstance(req.get("analysis"), dict):
                                analysis_flags = {k: bool(req["analysis"].get(k, True)) for k in ("features", "bpm", "key")}
                            elif isinstance(req, dict) and "analysis" not in req:
                                analysis_flags = {"features": True, "bpm": True, "key": True}
                            if req_track is not None and last_wf_request_track is not None and req_track != last_wf_request_track and not track_changed:
                                # D-480: the requested track changed without a playback-key change
                                # (e.g. backend restart mid-song) - same reset, but never on a beat
                                # that already reset above (would drop the new track's samples)
                                last_waveform_ack = -1
                                capture.discard_pending()
                            if req_track is not None:
                                last_wf_request_track = req_track
                            capture.set_requested(True)
                            capture.ensure_started()
                    else:
                        recording_active = False
                        capture.set_requested(False)
                pending_events.clear()  # D-591: the events rode with this beat
                last_sent = monotonic()
                last_key = key
                last_listener = listener
                beat_count += 1
                logger.debug("heartbeat sent (status=%s, heavy=%s)", status, include_heavy)
            except Exception as exc:
                logger.warning("heartbeat failed: %s", exc)
        await sleep(poll)
