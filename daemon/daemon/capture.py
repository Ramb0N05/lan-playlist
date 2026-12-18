"""D-471: optional loopback capture of the default audio output for waveforms.

Windows: WASAPI loopback via sounddevice (lazy import - the module must import
cleanly on headless CI and on machines without the dependency; the defined
no-loopback state then simply records nothing).

Linux (D-477, aendert D-471): subprocess chain of system tools instead of
sounddevice, because PortAudio's Linux host API is ALSA-only and does not
reliably list Pulse/PipeWire monitor sources (python-sounddevice issue #609;
Debian builds PortAudio without Pulse support). Under PulseAudio AND under
PipeWire (via pipewire-pulse, which implements the Pulse protocol including
pactl/parecord) the monitor of the default output is a source named
"<sink>.monitor"; `pactl get-default-sink` yields the sink name and
`parecord --device=@DEFAULT_MONITOR@` selects the default monitor directly
(pacat(1)). `parecord --raw --format=s16le --rate=44100 --channels=2` writes
raw PCM to stdout, read from the subprocess pipe in 17640-byte blocks (one 100 ms
stereo block at 44100 Hz s16le, D-484). pw-record (PipeWire tools) would be an
alternative target selector, but the Pulse path already covers PipeWire systems
via pipewire-pulse, so it is not wired in separately. Plain ALSA is NOT a
solution on its own: snd-aloop is a kernel loopback card that playback must be
explicitly routed into (alsa-project.org Matrix:Module-aloop) - it is only the
layer underneath. Missing tools, no audio server or no monitor -> defined
no-loopback state with a WARNING, no error path, nothing recorded.

D-477 sources:
- pacat(1) / pacat examples (ArchWiki PulseAudio): record the default monitor with
  `parecord --device=@DEFAULT_MONITOR@`; monitor sources are named "<sink>.monitor";
  `pactl get-default-sink` prints the default sink name.
  https://man.archlinux.org/man/pacat.1
  https://wiki.archlinux.org/title/PulseAudio/Examples
- pipewire-pulse implements the PulseAudio protocol (incl. pactl/parecord/pacat):
  https://docs.pipewire.org/page_module_protocol_pulse.html
- pw-record (PipeWire tools) as the native PipeWire recorder alternative:
  https://docs.pipewire.org/page_man_pw-record_1.html
- ALSA alone cannot capture other applications' output; snd-aloop needs explicit
  routing: https://alsa-project.org/wiki/Matrix:Module-aloop
- python-sounddevice issue #609 (PortAudio/ALSA does not list Pulse monitor sources
  reliably on Linux):
  https://github.com/python-sounddevice/python-sounddevice/issues/609

Rules: TRANSPORT of samples happens only while the backend requested recording
(waveform_record_requested in the heartbeat response) AND a track is playing. D-527: the
capture READ runs while a track plays (the loopback stream is started at play start and
stays open), so the leading blocks 0..k of a play are already buffered when the record
request arrives ~1 beat later - with a cold stream only the stream-open window (~200 ms)
is lost. D-484: blocks of BLOCK_MS = 100 ms with a per-channel RMS pair [l, r] (stereo;
one input channel is upmixed to both, more than two channels evaluate only the first two). D-501: the
block index is NOT mapped from a per-block get_state() call (on Linux that MPRIS
chain can take longer than 100 ms, so the loop would consume audio faster than the
reported position advances and skip already-used indices) - the heartbeat loop sets
an anchor (position_ms, monotonic_ts) after every get_state() and invalidates it on
playing/track changes; the capture thread interpolates the position of each block
middle from the anchor and snaps to a new anchor when it deviates by more than 500 ms
(seek). Samples are transported in the heartbeat as waveform_samples since the last
waveform_ack and deleted locally only after the ack.
"""

from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import sys
import threading
import time

import numpy as np

from . import analysis as audio_analysis

logger = logging.getLogger(__name__)

SAMPLE_RATE = 44100
BYTES_PER_SAMPLE = 2  # s16le
BLOCK_MS = 100  # D-484: one 100 ms block per capture step (10 blocks per second)
BLOCK_FRAMES = SAMPLE_RATE * BLOCK_MS // 1000  # 4410 frames per block
BLOCK_BYTES = BLOCK_FRAMES * 2 * BYTES_PER_SAMPLE  # one 100 ms stereo block = 17640 bytes
# D-593: cap of the tail drain (blocks) before take_pending_as_prev
TAIL_DRAIN_MAX_BLOCKS = 50


def _fionread_bytes(fd) -> int:
    """D-593: bytes currently queued in the pipe (FIONREAD ioctl, POSIX only).
    Returns 0 on any failure or on non-POSIX platforms (defined fallback)."""
    if sys.platform == "win32":
        return 0
    try:
        import fcntl
        import struct
        import termios

        buf = fcntl.ioctl(fd, termios.FIONREAD, struct.pack("i", 0))
        return max(0, struct.unpack("i", buf)[0])
    except Exception:
        return 0
# D-501: a new anchor position deviating from the extrapolated one by more than
# this is a seek - the mapping snaps to the new anchor from the next block on
ANCHOR_SEEK_SNAP_MS = 500


class _LinuxLoopbackStream:
    """Stream facade over a `parecord --raw` subprocess so the capture loop treats
    Windows (sounddevice InputStream) and Linux (subprocess pipe) identically:
    context manager + read(frames) -> (samples, overflowed). One read of `frames`
    frames consumes exactly frames * channels * 2 bytes of interleaved s16le PCM
    (D-484: 4410 frames * 2 channels * 2 bytes = 17640 bytes = one 100 ms stereo
    block at 44100 Hz). No audio device is touched by the tests: the process
    factory is injectable (S-03)."""

    def __init__(self, proc, sample_rate: int, channels: int = 2):
        self._proc = proc
        self._sample_rate = int(sample_rate)
        self.channels = int(channels)  # D-484: stereo loopback

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self._proc.terminate()
            self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        return False

    def read(self, frames: int):
        want = int(frames) * BYTES_PER_SAMPLE * self.channels
        chunk = self._proc.stdout.read(want)
        if len(chunk) < want:
            raise RuntimeError("loopback stream ended (no PulseAudio/PipeWire server or monitor gone)")
        # s16le, interleaved channels; the explicit little-endian dtype replaces the
        # manual byteorder check + byteswap; result is a 1-D float64 ndarray
        pcm = np.frombuffer(chunk, dtype="<i2").astype(np.float64) / 32768.0
        return pcm, False

    def queued_bytes(self) -> int:
        """D-593: bytes currently queued in the subprocess pipe (FIONREAD). 0 when the
        fd cannot be queried (non-POSIX, closed pipe, ...)."""
        try:
            return _fionread_bytes(self._proc.stdout.fileno())
        except Exception:
            return 0


def rms_value(samples) -> float:
    """RMS energy of one block (mono-mixed), clamped to 0..1 (numpy-vectorized)."""
    if samples is None:
        return 0.0
    vals = np.asarray(samples, dtype=np.float64)
    if vals.size == 0:
        return 0.0
    return float(min(1.0, np.sqrt(np.mean(vals * vals))))


def rms_stereo(samples, channels: int = 2) -> list[float]:
    """D-484: per-channel RMS pair [l, r] of one interleaved block, clamped to 0..1
    (numpy-vectorized). Channel decision tree: exactly 1 channel -> the mono value is
    copied to both channels (upmix); 2 channels -> one RMS per channel; more than 2 ->
    only the first two channels are evaluated. Channel separation uses stride slicing
    arr[c::ch], so lengths not divisible by the channel count stay semantically identical."""
    vals = np.asarray(samples, dtype=np.float64).reshape(-1) if samples is not None else np.zeros(0)
    ch = int(channels) if channels else 2
    if ch <= 1:
        v = rms_value(vals)
        return [v, v]
    out = []
    for c in range(2):
        chan = vals[c::ch]
        out.append(float(min(1.0, np.sqrt(np.mean(chan * chan)))) if chan.size else 0.0)
    return out


def block_index_for(progress_ms) -> int:
    """D-484: map the playback position to its 100 ms block index (never the wall
    clock, so seeks land in the right block)."""
    try:
        ms = float(progress_ms or 0)
    except (TypeError, ValueError):
        ms = 0.0
    return max(0, int(ms // BLOCK_MS))


class WaveformCapture:
    """Loopback capture in its own thread. The audio library is imported lazily
    inside _open_stream, so importing this module never requires sounddevice or
    an audio device (headless CI, S-03)."""

    def __init__(self, control=None, sample_rate: int = SAMPLE_RATE, process_factory=None, monotonic=None,
                 analysis_window_sec: float = audio_analysis.WINDOW_SEC,
                 analysis_min_sec: float = audio_analysis.MIN_ANALYSIS_SEC,
                 analysis_interval_sec: float = audio_analysis.ANALYSIS_INTERVAL_SEC,
                 output_latency_ms: float = 0.0,
                 restart_delay_sec: float = 2.0):
        self._control = control
        self._sample_rate = int(sample_rate)
        # D-477: injectable subprocess factory for the Linux path (tests, S-03);
        # defaults to subprocess.Popen. Signature: factory(cmd, stdout=..., stderr=...)
        self._process_factory = process_factory
        # D-501: injectable monotonic clock for tests (defaults to time.monotonic)
        self._monotonic = monotonic or time.monotonic
        # D-524: incremental feature accumulation for the evaluated analysis (key/BPM via
        # librosa) - NO PCM ring buffer anymore, only chroma/onset features per block
        self._analysis_window_sec = float(analysis_window_sec)
        self._analysis_min_sec = float(analysis_min_sec)
        self._analysis_interval_sec = float(analysis_interval_sec)
        self._acc = audio_analysis.SongAccumulator(
            self._sample_rate, window_sec=self._analysis_window_sec, min_sec=self._analysis_min_sec,
        )
        self._last_analysis_samples = 0
        self._analysis: dict = {"track_key": None, "track_mode": None, "bpm": None}
        self._lock = threading.Lock()
        self._pending: dict[int, list[float]] = {}  # block_index -> [l, r] (D-484)
        # D-569: pending per-block song-feature flags (block_index -> [flag, ...]) - only
        # the evaluated flag names are stored and transported, never PCM or spectral data
        self._pending_flags: dict[int, list[str]] = {}
        # D-545: prev buffer - the pending samples of the PREVIOUS track, moved aside
        # atomically at a track change and transported as waveform_samples_prev with the
        # change beat (and resent until the backend answers waveform_ack_prev)
        self._prev_pending: dict[int, list[float]] = {}
        # D-501: anchor (position_ms, monotonic_ts) set by the heartbeat loop after
        # every control.get_state(); the capture thread interpolates from it instead
        # of calling get_state() per block (which drifts on slow MPRIS chains)
        self._anchor: tuple[float, float] | None = None
        # D-607 (ersetzt die ts-basierte Abbildung D-501/D-595): the block index is derived
        # ONLY from the consumed sample count - _frames_consumed is increased by exactly
        # BLOCK_FRAMES per read, and every seek snap records the anchor basis
        # (_snap_basis = block index of the anchor position) together with the frame counter
        # at the snap (_snap_frames). idx = _snap_basis + (_frames_consumed - _snap_frames)
        # // BLOCK_FRAMES - 1, so the index rises by exactly 1 per read within a stream
        # epoch - no wall clock, no FIONREAD in the index path, collisions impossible.
        self._frames_consumed = 0
        self._snap_basis = 0
        self._snap_frames = 0
        # set on every stream open: the next set_anchor re-snaps the basis against the
        # new stream epoch (a cold-opened stream must not inherit a stale frame basis)
        self._force_snap = False
        # D-493: target block set from the backend's missing_blocks - None means
        # "record everything" (behaviour without a list, unchanged)
        self._targets: set[int] | None = None
        self._requested = False
        self._playing = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # D-608: librosa analysis runs on its own worker thread - the capture read loop
        # only enqueues PCM blocks into this thread-safe queue and never blocks on
        # analysis; worker exceptions are logged and never stop the capture thread
        self._analysis_queue: "queue.Queue" = queue.Queue()
        self._analysis_thread: threading.Thread | None = None
        self.loopback_available = False  # defined no-loopback state until a stream opens
        # D-593: the active stream + a lock so the tail drain (heartbeat thread) and the
        # capture read (capture thread) never interleave on the same pipe
        self._stream = None
        self._stream_lock = threading.Lock()
        # D-538: output latency (ms) subtracted before the block index is formed - the
        # loopback PCM reaches the monitor L seconds after the player clock, so the
        # waveform content of song time T lands at index (T + L) / BLOCK_MS without it.
        # Default 0 keeps the D-501 mapping unchanged.
        self._output_latency_ms = max(0.0, float(output_latency_ms or 0.0))
        # D-613 (P7): delay between auto-restarts of the capture thread after a crash
        self._restart_delay_sec = max(0.0, float(restart_delay_sec))

    # --- pure mapping (unit-tested without any audio device) ---

    @staticmethod
    def rms(samples, channels: int = 2) -> list[float]:
        return rms_stereo(samples, channels)

    @staticmethod
    def block_for(progress_ms) -> int:
        return block_index_for(progress_ms)

    def set_target_blocks(self, blocks) -> None:
        """D-493: set the target block set (missing_blocks from the backend's record
        request). None -> record every block (behaviour without a list, unchanged)."""
        with self._lock:
            if blocks is None:
                self._targets = None
            else:
                try:
                    self._targets = {int(b) for b in blocks}
                except (TypeError, ValueError):
                    self._targets = None

    def ingest_block(self, samples, progress_ms, channels: int = 2) -> list[float] | None:
        """D-484: map one audio block to its 100 ms block index via progress_ms and
        store its per-channel RMS pair [l, r] (legacy entry point kept for tests)."""
        return self.ingest_block_index(samples, block_index_for(progress_ms), channels)

    def ingest_block_index(self, samples, idx: int, channels: int = 2) -> list[float] | None:
        """D-484/D-501: store the per-channel RMS pair [l, r] of the block with the
        given index. Returns the pair, or None when the block index already exists
        (no double write; a seek backwards never overwrites). D-493: with a target
        set, only blocks in the set are captured - all other blocks are skipped
        (not stored, not transported)."""
        with self._lock:
            if idx in self._pending:
                return None
            if self._targets is not None and idx not in self._targets:
                return None  # D-493: not in the requested missing-blocks set -> skip
            pair = rms_stereo(samples, channels)
            self._pending[idx] = pair
            return pair

    # --- D-501: anchor interpolation (heartbeat-driven, not per block) ---

    def set_anchor(self, position_ms, monotonic_ts=None) -> None:
        """D-501/D-607: set the anchor (playback position + its monotonic timestamp). The
        heartbeat loop calls this after every control.get_state() with a position.
        A deviation from the extrapolated position of more than ANCHOR_SEEK_SNAP_MS
        is a seek: the mapping snaps to the new anchor from the next block on. D-607:
        on every snap the anchor basis is recomputed as the block index of the anchor
        position minus the effective output latency (basis = (pos - latency - BLOCK_MS/2)
        // BLOCK_MS, clamped to >= 0) and the current consumed-frame counter is recorded;
        from the next read on the index is basis + blocks read since the snap (see
        block_index_for_read). The ingest dedup still prevents rewriting old indices."""
        try:
            pos = float(position_ms)
        except (TypeError, ValueError):
            return
        ts = self._monotonic() if monotonic_ts is None else float(monotonic_ts)
        with self._lock:
            if self._anchor is not None and not self._force_snap:
                old_pos, old_ts = self._anchor
                extrapolated = old_pos + (ts - old_ts) * 1000.0
                if abs(pos - extrapolated) <= ANCHOR_SEEK_SNAP_MS:
                    # D-507: within the snap threshold the existing anchor stays - small
                    # jitter (e.g. quantized positions, varying get_state latency) must
                    # not move the block mapping; only a real seek snaps it
                    return
            basis = max(0, int((pos - self._output_latency_ms - BLOCK_MS * 0.5) // BLOCK_MS))
            self._snap_basis = basis
            self._snap_frames = self._frames_consumed
            self._force_snap = False
            self._anchor = (pos, ts)

    def invalidate_anchor(self) -> None:
        """D-501: drop the anchor (playing/track change) - blocks captured without a
        valid anchor are discarded in a defined way until the next beat sets a new
        anchor (the loop calls get_state() before every beat, so the first anchor
        always precedes the first record request)."""
        with self._lock:
            self._anchor = None

    def set_output_latency_ms(self, ms) -> None:
        """D-538: set the effective output latency (auto-estimated sink latency plus
        the configured surcharge) that is subtracted before the block index is formed.
        Lock-guarded; invalid values are ignored, negative values clamp to 0."""
        try:
            value = float(ms)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._output_latency_ms = max(0.0, value)

    def output_latency_ms(self) -> float:
        """D-538: the currently effective output latency in ms."""
        with self._lock:
            return self._output_latency_ms

    def block_index_for_read(self) -> int | None:
        """D-607 (ersetzt D-501/D-538/D-595 block_index_for_ts): block index of the
        capture read that JUST completed. The index comes ONLY from the consumed sample
        count: the frame counter is increased by exactly BLOCK_FRAMES per read and the
        index is _snap_basis + (_frames_consumed - _snap_frames) // BLOCK_FRAMES - 1.
        Within one stream epoch the index therefore rises by exactly 1 per read and each
        index is used at most once - no wall clock and no FIONREAD backlog enter the
        index path, so burst reads after a stall can no longer collapse onto the live
        index (the D-595 symptom is removed by construction). Without a valid anchor
        the block is discarded (None) and the frames are still counted, so a later snap
        stays consistent. The effective output latency is applied via the anchor basis
        at every snap (set_anchor), not per read."""
        with self._lock:
            if self._anchor is None:
                self._frames_consumed += BLOCK_FRAMES
                return None
            self._frames_consumed += BLOCK_FRAMES
            idx = self._snap_basis + (self._frames_consumed - self._snap_frames) // BLOCK_FRAMES - 1
            return max(0, idx)

    # --- state driven by the heartbeat loop ---

    def set_requested(self, requested: bool) -> None:
        with self._lock:
            self._requested = bool(requested)

    def sync_playback(self, playback: dict | None) -> None:
        playing = bool((playback or {}).get("playing")) and bool((playback or {}).get("title"))
        with self._lock:
            self._playing = playing

    def active(self) -> bool:
        """Transport/analysis gate: only while the backend requested recording AND a track
        plays. The capture READ itself is wider (D-527: see _run) so the leading blocks of
        a play are already buffered when the request arrives."""
        with self._lock:
            return self._requested and self._playing

    def playing(self) -> bool:
        """D-527: capture reads while a track plays (warm loopback stream), regardless of a
        record request - samples are ingested into _pending and only TRANSPORTED when the
        backend requested the recording (heartbeat gate). Unrequested pending samples of a
        play are discarded on the next track change (discard_pending)."""
        with self._lock:
            return self._playing

    def samples_since(self, ack_max: int) -> list[list]:
        """D-484: (block_index, [l, r]) pairs newer than the last ack, sorted by block."""
        with self._lock:
            return [[k, self._pending[k]] for k in sorted(self._pending) if k > ack_max]

    def flags_since(self, ack_max: int) -> list[list]:
        """D-569: (block_index, [flags]) pairs newer than the last ack, sorted by block -
        acked by the same waveform_ack as the samples (same block indices)."""
        with self._lock:
            return [[k, list(self._pending_flags[k])] for k in sorted(self._pending_flags) if k > ack_max]

    def ack(self, max_idx: int) -> None:
        """Delete all samples confirmed by the backend (block_index <= ack). D-569: the
        confirmed feature flags are deleted with the same ack."""
        with self._lock:
            for k in [k for k in self._pending if k <= max_idx]:
                del self._pending[k]
            for k in [k for k in self._pending_flags if k <= max_idx]:
                del self._pending_flags[k]

    def discard_pending(self) -> None:
        """D-480: drop all not-yet-acked samples - called on a track change, they belong
        to the previous track and must never be merged into the new track's row."""
        with self._lock:
            self._pending.clear()

    def take_pending_as_prev(self) -> None:
        """D-545: atomically move the complete _pending content into the prev buffer
        (called at a track change instead of discard_pending, so the previous track's
        end blocks ride with the change beat as waveform_samples_prev). When the prev
        buffer still holds an UNACKED batch (a second change arrived before the
        backend confirmed the first), the older batch is dropped with a WARNING -
        defined state, the newer batch wins."""
        with self._lock:
            if self._prev_pending:
                logger.warning(
                    "dropping unacked prev sample batch (%d blocks) - track changed again before waveform_ack_prev",
                    len(self._prev_pending),
                )
                self._prev_pending.clear()
            self._prev_pending = dict(self._pending)
            self._pending.clear()

    def prev_samples(self) -> list[list]:
        """D-545: (block_index, [l, r]) pairs of the prev buffer, sorted by block -
        resent on every beat until the backend answers waveform_ack_prev."""
        with self._lock:
            return [[k, self._prev_pending[k]] for k in sorted(self._prev_pending)]

    def ack_prev(self) -> None:
        """D-545: the backend confirmed the prev batch (waveform_ack_prev) - empty the
        prev buffer. NEVER touches _pending: a prev block index belongs to the previous
        track and must never be passed to ack() (it would delete the new track's
        not-yet-sent low indices)."""
        with self._lock:
            self._prev_pending.clear()

    def drain_tail(self, max_blocks: int = TAIL_DRAIN_MAX_BLOCKS, latency_ms: float | None = None) -> int:
        """D-593/D-609: tail drain before take_pending_as_prev() - unread pipe data
        (FIONREAD) is read and ingested with the last valid anchor (D-607: the shared
        frame counter keeps the indices monotonic), so the previous track's tail blocks
        are not lost at a track change. D-609: with `latency_ms` the drain reads at
        least that latency worth of blocks (the loopback buffer holds ~latency of old
        audio), capped at max_blocks. Returns the number of blocks drained. Defined
        fallback: without a queued_bytes-capable stream, on lock timeout (the capture
        thread is inside a blocking read) or on a stream error, nothing is drained (0)."""
        stream = self._stream
        queued_fn = getattr(stream, "queued_bytes", None)
        if stream is None or not callable(queued_fn):
            return 0
        try:
            queued = int(queued_fn())
        except Exception:
            return 0
        n_blocks = min(max_blocks, queued // BLOCK_BYTES)
        if latency_ms is not None:
            try:
                latency_blocks = int((float(latency_ms) + BLOCK_MS - 1) // BLOCK_MS)
            except (TypeError, ValueError):
                latency_blocks = 0
            n_blocks = min(max_blocks, max(n_blocks, latency_blocks))
        if n_blocks <= 0:
            return 0
        if not self._stream_lock.acquire(timeout=0.5):
            return 0  # capture thread holds the pipe in a blocking read -> skip (defined)
        drained = 0
        try:
            for _ in range(n_blocks):
                try:
                    data, _overflowed = stream.read(frames=BLOCK_FRAMES)
                except Exception:
                    break  # stream ended mid-drain -> keep what was read
                samples = np.asarray(data, dtype=np.float64).reshape(-1)
                channels = getattr(stream, "channels", 2)
                idx = self.block_index_for_read()  # D-607: frame-count based, shared with the read loop
                if idx is not None:
                    self.ingest_block_index(samples, idx, channels)
                    drained += 1
        finally:
            self._stream_lock.release()
        return drained

    # --- D-519: evaluated key/BPM analysis of the rolling PCM window ---

    def analysis(self) -> dict:
        """D-519: the currently evaluated values {track_key, track_mode, bpm} (None until
        estimable) - only these evaluated values are ever transported in the heartbeat,
        never PCM or spectral data."""
        with self._lock:
            return dict(self._analysis)

    def reset_analysis(self) -> None:
        """D-524 (aendert D-569): drop the accumulated features and the analysis - called on a
        track change, the previous track's audio must not leak into the new track's key/BPM;
        the pending feature flags are reset with it (analog reset, D-569)."""
        with self._lock:
            self._acc.reset()
            self._last_analysis_samples = 0
            self._analysis = {"track_key": None, "track_mode": None, "bpm": None}
            self._pending_flags.clear()

    def final_analysis(self) -> dict:
        """D-524: the END-OF-SONG estimate recomputed from the FULL accumulation since the
        song start (chroma sum + complete onset envelope) - called by the heartbeat loop on
        the beat that observes a track change/stop, BEFORE reset_analysis() discards it."""
        with self._lock:
            if self._acc.total_samples <= 0:
                return dict(self._analysis)
            return self._acc.final_estimate()

    def _feed_analysis(self, samples, channels: int, block_idx: int | None = None) -> None:
        """D-608 (aendert D-524/D-569): hand one captured block to the analysis worker
        via the thread-safe queue - the read loop never blocks on librosa. Only while
        recording is active (requested AND playing) blocks are queued at all."""
        with self._lock:
            active = self._requested and self._playing
        if not active:
            return
        self._analysis_queue.put((samples, int(channels), block_idx))

    def _process_analysis_item(self, item) -> None:
        """D-608: one queued block - feed the accumulator, move newly detected feature
        flags into _pending_flags (first write wins per block index, D-569) and re-run the
        live estimate every analysis_interval_sec of audio (D-524)."""
        samples, channels, block_idx = item
        mono = audio_analysis._mono(samples, channels)
        with self._lock:
            self._acc.feed(mono, block_idx=block_idx)
            for idx, flags in self._acc.take_feature_flags().items():
                if idx not in self._pending_flags:
                    self._pending_flags[idx] = list(flags)
            interval = int(self._analysis_interval_sec * self._sample_rate)
            total = self._acc.total_samples
            due = total - self._last_analysis_samples >= interval
            if due:
                self._last_analysis_samples = total
            acc = self._acc
        if due:
            result = acc.live_estimate()  # snapshot inside, librosa outside the capture lock
            with self._lock:
                self._analysis = result

    def _analysis_worker(self) -> None:
        """D-608: analysis worker thread - consumes the queued PCM blocks; a failing
        item is logged and skipped, it must never stop the worker or the capture thread."""
        while not self._stop.is_set():
            try:
                item = self._analysis_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self._process_analysis_item(item)
            except Exception as exc:
                logger.warning("waveform analysis item failed (skipped): %s", exc)

    def _drain_analysis_queue(self) -> int:
        """D-608: process all queued blocks synchronously (tests without a worker thread)."""
        n = 0
        while True:
            try:
                item = self._analysis_queue.get_nowait()
            except queue.Empty:
                return n
            self._process_analysis_item(item)
            n += 1

    # --- loopback thread ---

    def ensure_started(self) -> None:
        """Start the capture thread (and the D-608 analysis worker) lazily on the first
        recording request. The thread runs the D-613 supervisor (_run_supervised), so a
        crash or a dead stream auto-restarts instead of waiting for the next play start."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run_supervised, name="waveform-capture", daemon=True)
            self._thread.start()
            if self._analysis_thread is None or not self._analysis_thread.is_alive():
                self._analysis_thread = threading.Thread(target=self._analysis_worker, name="waveform-analysis", daemon=True)
                self._analysis_thread.start()

    def _open_stream(self):
        """Open the loopback input stream of the default output device, per platform
        (platform switch like control/devices via sys.platform). Any failure raises and
        the caller stays in the defined no-loopback state."""
        if sys.platform == "win32":
            return self._open_stream_windows()
        return self._open_stream_linux()

    def _open_stream_windows(self):
        """Windows: WASAPI loopback via sounddevice. Lazy import: without sounddevice
        or without a usable device this raises and the caller stays in the
        no-loopback state."""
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
        kwargs = {"device": output_device, "channels": 2, "samplerate": self._sample_rate, "dtype": "float32"}  # D-484: stereo
        if extra is not None:
            kwargs["extra_settings"] = extra
        return sd.InputStream(**kwargs)

    def _default_monitor_device(self) -> str:
        """D-477: resolve the Pulse/PipeWire monitor source of the default output:
        "<sink>.monitor" via `pactl get-default-sink` (works under PipeWire through
        pipewire-pulse as well), or the generic "@DEFAULT_MONITOR@" selector when
        pactl is unavailable or fails (pacat(1))."""
        if shutil.which("pactl"):
            try:
                out = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True, timeout=5)
                sink = (out.stdout or "").strip()
                if out.returncode == 0 and sink:
                    return f"{sink}.monitor"
            except Exception:
                pass
        return "@DEFAULT_MONITOR@"

    def _open_stream_linux(self):
        """D-477: Linux loopback via the system-tool subprocess chain - `parecord
        --raw` (pulseaudio-utils, or pipewire-pulse on PipeWire systems) reading the
        default monitor as raw s16le/44100/stereo on stdout (D-484). No new Python
        dependency. Missing tools raise and the caller stays in the no-loopback state."""
        if not shutil.which("parecord"):
            raise RuntimeError("parecord not found - install pulseaudio-utils (PulseAudio) or pipewire-pulse (PipeWire)")
        device = self._default_monitor_device()
        cmd = [
            "parecord",
            "--raw",
            "--format=s16le",
            f"--rate={self._sample_rate}",
            "--channels=2",  # D-484: stereo
            f"--device={device}",
        ]
        factory = self._process_factory or subprocess.Popen
        proc = factory(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return _LinuxLoopbackStream(proc, self._sample_rate, channels=2)

    def _run_supervised(self) -> None:
        """D-613 (P7): supervise the capture loop - when _run crashes (exception) or
        returns (stream ended / no-loopback state), the capture restarts automatically
        after _restart_delay_sec and the restart is logged, instead of the thread dying
        until the next play start. Runs while _stop is not set."""
        restarts = 0
        while not self._stop.is_set():
            try:
                self._run()
            except Exception as exc:
                restarts += 1
                logger.warning("waveform capture thread crashed, auto-restarting (#%d): %s", restarts, exc)
            else:
                if not self._stop.is_set():
                    restarts += 1
                    logger.info("waveform capture stream ended, auto-restarting (#%d)", restarts)
            self.loopback_available = False
            self._stop.wait(self._restart_delay_sec)
        logger.info("waveform capture thread stopped (auto-restarts=%d)", restarts)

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
        self._stream = stream  # D-593: exposed for the tail drain
        with self._lock:
            # D-607: a fresh stream epoch restarts the consumed-frame counter; the next
            # set_anchor re-snaps the anchor basis against the new stream (_force_snap),
            # so a cold-opened stream does not inherit a stale frame basis
            self._frames_consumed = 0
            self._snap_frames = 0
            self._force_snap = True
        try:
            with stream:
                while not self._stop.is_set():
                    if not self.playing():
                        # no playing track -> record nothing (D-527: the read gate is
                        # `playing`, not `requested` - see the warm-capture note above)
                        self._stop.wait(0.25)
                        continue
                    with self._stream_lock:  # D-593: the tail drain never interleaves with a read
                        data, _overflowed = stream.read(frames=BLOCK_FRAMES)  # one 100 ms block (D-484)
                    # both paths (Windows sounddevice ndarray, Linux pipe ndarray) yield a
                    # 1-D float64 ndarray directly - no list round-trip anymore
                    samples = np.asarray(data, dtype=np.float64).reshape(-1)
                    channels = getattr(stream, "channels", 2)
                    # D-501/D-607: the capture thread NEVER calls control.get_state() per
                    # block (on Linux that is a chain of up to five subprocess spawns
                    # and drifts against the 100 ms block grid, losing ~50% of blocks) -
                    # the block index comes from the consumed frame count plus the
                    # heartbeat-set anchor basis (no wall clock, no FIONREAD in the path)
                    idx = self.block_index_for_read()
                    if idx is not None:
                        self.ingest_block_index(samples, idx, channels)
                    # else: no valid anchor -> block discarded (defined state)
                    self._feed_analysis(samples, channels, block_idx=idx)  # D-519/D-569: rolling key/BPM + feature flags
        except Exception as exc:
            logger.warning("waveform loopback capture stopped: %s", exc)
            self.loopback_available = False
        finally:
            self._stream = None  # D-593: no drain target anymore
