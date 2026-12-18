"""D-610 (P4): real loopback latency measurement of the default output.

The loopback PCM reaches the monitor L seconds after the player clock (player
buffer + sink buffer + device-internal latency), so the block mapping needs the
REAL latency L, not only the queryable sink estimate. This module measures L
directly, with a configurable method (config key `waveform_latency_mode`,
env DAEMON_WAVEFORM_LATENCY_MODE, default "active"):

- active (default): time-to-first-byte when opening the monitor stream; shortly
  before the song end (last SONG_END_REMEASURE_WINDOW_MS = 5 s before
  duration_ms) the value is determined again and adjusted.
- click: a short click via `paplay` into the default sink, its onset in the
  monitor recording is the latency.
- passive: the onset of the music at play start in the loopback.
- lazy: one measurement at the first capture start, NO re-measurement before
  the song end.
- hybrid: time-to-first-byte at stream open plus a click refinement before the
  song end.

Application at the song end: only for the tail-drain duration after a stop/track
change (the drain then reads the measured latency long); the measured latency
there ignores the config correction (waveform_latency_compensation_ms). Results
are cached in the daemon state file latency_state.json (same file as the D-596
alsa-factor cache, additional keys) and logged. Measurement runs only on the
playback PC; all subprocess/IO hooks are injectable so tests never touch a real
audio server (S-03).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

LATENCY_MODES = ("click", "passive", "lazy", "hybrid", "active")
DEFAULT_LATENCY_MODE = "active"
# D-610: "kurz vor Songende" = the last 5 s before duration_ms
SONG_END_REMEASURE_WINDOW_MS = 5000
MIN_LATENCY_MS = 0.0
MAX_LATENCY_MS = 10000.0

# D-610: cache keys inside the shared latency_state.json (the D-596 alsa-factor cache
# lives in the same file under its own keys and is unaffected)
CACHE_KEY_MS = "loopback_latency_ms"
CACHE_KEY_AT = "loopback_latency_measured_at"
CACHE_KEY_METHOD = "loopback_latency_method"


def normalize_mode(mode) -> str:
    """D-610: invalid/missing mode -> DEFAULT_LATENCY_MODE (documented default)."""
    if isinstance(mode, str) and mode.strip().lower() in LATENCY_MODES:
        return mode.strip().lower()
    return DEFAULT_LATENCY_MODE


def state_file_path() -> Path:
    """D-610: same daemon state file as the D-596 alsa-factor cache
    ($XDG_STATE_HOME/lan-playlist-daemon/latency_state.json, else ~/.local/state)."""
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "lan-playlist-daemon" / "latency_state.json"


def _clamp_ms(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return min(MAX_LATENCY_MS, max(MIN_LATENCY_MS, v))


def load_cached_latency(state_path: Path | None = None) -> float | None:
    """D-610: cached measured loopback latency in ms (None when absent/unreadable)."""
    path = state_path or state_file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _clamp_ms(data.get(CACHE_KEY_MS))
    except Exception:
        return None


def save_cached_latency(ms: float, method: str, state_path: Path | None = None) -> None:
    """D-610: persist the measured latency in the shared state file (best effort -
    merges with the existing content so the D-596 alsa-factor cache is kept)."""
    path = state_path or state_file_path()
    try:
        import datetime as _dt

        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[CACHE_KEY_MS] = _clamp_ms(ms)
        data[CACHE_KEY_AT] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        data[CACHE_KEY_METHOD] = str(method)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("could not write latency state file: %s", exc)


class LatencyProbe:
    """D-610: measures the real loopback latency per the configured mode. All IO
    hooks (stream open, click player, clock, state file) are injectable; every
    failure lands in a defined None state (never raises)."""

    def __init__(self, mode=DEFAULT_LATENCY_MODE, process_factory=None, monotonic=None,
                 state_path: Path | None = None, open_monitor=None, click_player=None):
        self._mode = normalize_mode(mode)
        self._process_factory = process_factory or subprocess.Popen
        self._monotonic = monotonic or time.monotonic
        self._state_path = state_path
        # injectable IO hooks (tests, S-03): open_monitor() -> stream with read(frames)
        # and a close(), click_player() -> None (plays the click into the default sink).
        # Defaults wire the real Linux tools (parecord/paplay) lazily - only ever called
        # on the playback PC, never at import time and never on Windows/headless CI
        if open_monitor is None and sys.platform != "win32":
            open_monitor = self._default_open_monitor
        if click_player is None and sys.platform != "win32":
            click_player = self._default_click_player
        self._open_monitor = open_monitor
        self._click_player = click_player

    @property
    def mode(self) -> str:
        return self._mode

    # --- measurement primitives (injectable, never raise) ---

    def measure_ttfb_ms(self, open_fn=None) -> float | None:
        """D-610: time-to-first-byte of the monitor stream (base of active/lazy/
        hybrid) - open the default monitor and measure until the first PCM arrives."""
        open_fn = open_fn or self._open_monitor
        if open_fn is None:
            return None  # no monitor available on this platform/state
        try:
            t0 = self._monotonic()
            stream = open_fn()
            try:
                stream.read(frames=4410)  # first read blocks until the first block arrives
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            dt_ms = (self._monotonic() - t0) * 1000.0
        except Exception as exc:
            logger.warning("loopback latency ttfb measurement failed: %s", exc)
            return None
        return _clamp_ms(dt_ms)

    def measure_click_ms(self, click_fn=None, open_fn=None) -> float | None:
        """D-610: click refinement (modes click/hybrid) - play a short click into the
        default sink while recording the monitor; the onset in the record is L."""
        click_fn = click_fn or self._click_player
        open_fn = open_fn or self._open_monitor
        if click_fn is None or open_fn is None:
            return None
        import numpy as np

        try:
            stream = open_fn()
            try:
                t0 = self._monotonic()
                click_fn()  # paplay click into the default sink
                # read until the click onset (first block above a small RMS threshold)
                onset_ms = None
                for _ in range(50):  # cap 5 s
                    data, _ = stream.read(frames=441)  # 10 ms
                    arr = np.asarray(data, dtype=np.float64)
                    if arr.size and float(np.sqrt(np.mean(arr * arr))) > 1e-3:
                        onset_ms = (self._monotonic() - t0) * 1000.0
                        break
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
        except Exception as exc:
            logger.warning("loopback latency click measurement failed: %s", exc)
            return None
        return _clamp_ms(onset_ms) if onset_ms is not None else None

    # --- mode-level entry points ---

    def measure_start(self) -> float | None:
        """D-610: measurement at daemon start (and, for lazy, at the first capture
        start) - active/hybrid/lazy use time-to-first-byte, click uses the click,
        passive has nothing to measure before the first play (None)."""
        if self._mode in ("active", "lazy", "hybrid"):
            ms = self.measure_ttfb_ms()
        elif self._mode == "click":
            ms = self.measure_click_ms()
        else:  # passive
            ms = None
        if ms is not None:
            self._log_and_cache(ms, "start")
        return ms

    def remeasure_before_song_end(self, position_ms, duration_ms) -> float | None:
        """D-610: re-measurement in the last SONG_END_REMEASURE_WINDOW_MS before
        duration_ms - active: ttfb again, hybrid: click refinement, click: click,
        lazy/passive: no re-measurement (None). Outside the window: None (no-op)."""
        try:
            pos = float(position_ms or 0)
            dur = float(duration_ms or 0)
        except (TypeError, ValueError):
            return None
        if dur <= 0 or pos < 0 or dur - pos > SONG_END_REMEASURE_WINDOW_MS:
            return None
        if self._mode == "active":
            ms = self.measure_ttfb_ms()
            method = "ttfb"
        elif self._mode == "hybrid":
            ms = self.measure_click_ms()
            method = "click"
        elif self._mode == "click":
            ms = self.measure_click_ms()
            method = "click"
        else:  # lazy / passive: no re-measure before the song end
            return None
        if ms is not None:
            self._log_and_cache(ms, f"song-end/{method}")
        return ms

    def cached(self) -> float | None:
        return load_cached_latency(self._state_path)

    def _log_and_cache(self, ms: float, method: str) -> None:
        logger.info(
            "loopback latency measured: %.2f ms (mode=%s method=%s) - cached in %s",
            ms, self._mode, method, self._state_path or state_file_path(),
        )
        save_cached_latency(ms, f"{self._mode}/{method}", self._state_path)

    # --- default Linux IO hooks (real audio server only; never used in tests) ---

    def _default_open_monitor(self):
        """Open the default monitor via parecord (same chain as the capture)."""
        if not shutil.which("parecord"):
            raise RuntimeError("parecord not found")
        sink = "@DEFAULT_MONITOR@"
        if shutil.which("pactl"):
            try:
                out = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True, timeout=5)
                name = (out.stdout or "").strip()
                if out.returncode == 0 and name:
                    sink = f"{name}.monitor"
            except Exception:
                pass
        cmd = ["parecord", "--raw", "--format=s16le", "--rate=44100", "--channels=2", f"--device={sink}"]
        proc = self._process_factory(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        class _Mon:
            def read(self, frames: int):
                want = int(frames) * 4
                chunk = proc.stdout.read(want)
                if len(chunk) < want:
                    raise RuntimeError("monitor stream ended")
                import numpy as np

                return np.frombuffer(chunk, dtype="<i2").astype(np.float64) / 32768.0, False

            def close(self):
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        return _Mon()

    def _default_click_player(self):
        """Play a short click via paplay into the default sink (raw s16le on stdin)."""
        import numpy as np

        if not shutil.which("paplay"):
            raise RuntimeError("paplay not found")
        click = np.zeros(441 * 2, dtype="<i2")
        click[: 220 * 2] = (np.sin(np.linspace(0, 2 * np.pi * 1000 * 0.005, 220 * 2)) * 20000).astype("<i2")
        proc = subprocess.run(
            ["paplay", "--raw", "--format=s16le", "--rate=44100", "--channels=2"],
            input=click.tobytes(), capture_output=True, timeout=5,
        )
        return proc.returncode
