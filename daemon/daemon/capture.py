"""D-471: optional loopback capture of the default audio output for waveforms.

Windows: WASAPI loopback via sounddevice (lazy import - the module must import
cleanly on headless CI and on machines without the dependency; the defined
no-loopback state then simply records nothing). Linux without a PulseAudio monitor
stays in the no-loopback state as well.

Rules: recording happens only while the backend requested it (waveform_record_requested
in the heartbeat response) AND a track is currently playing. Exactly one RMS value
per second; the second index is mapped from progress_ms of the playback report
(never from the wall clock), so seeks land in the right second and no bucket is
written twice. Samples are transported in the heartbeat as waveform_samples since
the last waveform_ack and deleted locally only after the ack.
"""

from __future__ import annotations

import logging
import math
import threading

logger = logging.getLogger(__name__)

SAMPLE_RATE = 44100


def rms_value(samples) -> float:
    """RMS energy of one block (mono-mixed), clamped to 0..1. One value per second
    is enough for the bar look (no FFT)."""
    vals = [float(s) for s in samples] if samples is not None else []
    if not vals:
        return 0.0
    acc = 0.0
    for s in vals:
        acc += s * s
    return min(1.0, math.sqrt(acc / len(vals)))


def second_index_for(progress_ms) -> int:
    """Map the playback position to its second bucket (never the wall clock)."""
    try:
        ms = float(progress_ms or 0)
    except (TypeError, ValueError):
        ms = 0.0
    return max(0, int(ms // 1000))


class WaveformCapture:
    """Loopback capture in its own thread. The audio library is imported lazily
    inside _open_stream, so importing this module never requires sounddevice or
    an audio device (headless CI, S-03)."""

    def __init__(self, control=None, sample_rate: int = SAMPLE_RATE):
        self._control = control
        self._sample_rate = int(sample_rate)
        self._lock = threading.Lock()
        self._pending: dict[int, float] = {}
        self._requested = False
        self._playing = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.loopback_available = False  # defined no-loopback state until a stream opens

    # --- pure mapping (unit-tested without any audio device) ---

    @staticmethod
    def rms(samples) -> float:
        return rms_value(samples)

    @staticmethod
    def second_for(progress_ms) -> int:
        return second_index_for(progress_ms)

    def ingest_block(self, samples, progress_ms) -> float | None:
        """Map one audio block to its second bucket via progress_ms and store its RMS.
        Returns the value, or None when the bucket already exists (no double write;
        a seek backwards never overwrites)."""
        idx = second_index_for(progress_ms)
        with self._lock:
            if idx in self._pending:
                return None
            value = rms_value(samples)
            self._pending[idx] = value
            return value

    # --- state driven by the heartbeat loop ---

    def set_requested(self, requested: bool) -> None:
        with self._lock:
            self._requested = bool(requested)

    def sync_playback(self, playback: dict | None) -> None:
        playing = bool((playback or {}).get("playing")) and bool((playback or {}).get("title"))
        with self._lock:
            self._playing = playing

    def active(self) -> bool:
        with self._lock:
            return self._requested and self._playing

    def samples_since(self, ack_max: int) -> list[list]:
        """(second_index, value) pairs newer than the last ack, sorted by second."""
        with self._lock:
            return [[k, self._pending[k]] for k in sorted(self._pending) if k > ack_max]

    def ack(self, max_idx: int) -> None:
        """Delete all samples confirmed by the backend (second_index <= ack)."""
        with self._lock:
            for k in [k for k in self._pending if k <= max_idx]:
                del self._pending[k]

    # --- loopback thread ---

    def ensure_started(self) -> None:
        """Start the capture thread lazily on the first recording request."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="waveform-capture", daemon=True)
            self._thread.start()

    def _open_stream(self):
        """Open the loopback input stream of the default output device. Lazy import:
        without sounddevice or without a usable device this raises and the caller
        stays in the no-loopback state."""
        import sounddevice as sd  # lazy: headless CI never imports this (S-03)

        output_device = sd.default.device[1]
        if output_device is None:
            raise RuntimeError("no default output device")
        extra = None
        wasapi = getattr(sd, "WasapiSettings", None)
        if wasapi is not None:
            try:
                extra = wasapi(loopback=True)  # Windows WASAPI loopback
            except TypeError:
                extra = None
        kwargs = {"device": output_device, "channels": 2, "samplerate": self._sample_rate, "dtype": "float32"}
        if extra is not None:
            kwargs["extra_settings"] = extra
        return sd.InputStream(**kwargs)

    def _run(self) -> None:
        try:
            stream = self._open_stream()
        except Exception as exc:
            # defined no-loopback state: no audio device / no loopback support / no
            # library - recording is simply impossible, nothing else breaks
            logger.warning("waveform loopback unavailable (no-loopback state): %s", exc)
            self.loopback_available = False
            return
        self.loopback_available = True
        logger.info("waveform loopback capture started (sample_rate=%s)", self._sample_rate)
        try:
            with stream:
                while not self._stop.is_set():
                    if not self.active():
                        # no request or no playing track -> record nothing
                        self._stop.wait(0.25)
                        continue
                    data, _overflowed = stream.read(frames=self._sample_rate)  # one 1 s block
                    playback = {}
                    try:
                        playback = self._control.get_state() if self._control is not None else {}
                    except Exception:
                        playback = {}
                    self.ingest_block(data.flatten().tolist(), (playback or {}).get("position_ms"))
        except Exception as exc:
            logger.warning("waveform loopback capture stopped: %s", exc)
            self.loopback_available = False
