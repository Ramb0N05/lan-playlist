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

from .. import analysis as audio_analysis


SAMPLE_RATE = 44100


BYTES_PER_SAMPLE = 2  # s16le


BLOCK_MS = 100  # D-484: one 100 ms block per capture step (10 blocks per second)


BLOCK_FRAMES = SAMPLE_RATE * BLOCK_MS // 1000  # 4410 frames per block


BLOCK_BYTES = BLOCK_FRAMES * 2 * BYTES_PER_SAMPLE  # one 100 ms stereo block = 17640 bytes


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

