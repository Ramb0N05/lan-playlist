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

from .waveform_capture import *  # noqa: F401,F403
from .core import *  # noqa: F401,F403
from .core import _fionread_bytes  # noqa: F401
from .core import _LinuxLoopbackStream  # noqa: F401


# --- split-module compat: forward attribute writes to the owning submodule (and any
# sibling sharing a header-imported name) so monkeypatch on the package behaves like on
# the former single module (MOD-D1..D4) ---
import sys as _sys
from types import ModuleType as _MT


class _SplitPackage(_MT):
    def __setattr__(self, name, value):
        mod = _OWNERS.get(name)
        targets = []
        if mod is not None:
            targets.append(_sys.modules.get(__name__ + "." + mod))
        for _m in _SUBMODULES:
            _full = _sys.modules.get(__name__ + "." + _m)
            if _full is not None and name in vars(_full):
                targets.append(_full)
        for _t in targets:
            if _t is not None:
                object.__setattr__(_t, name, value)
        super().__setattr__(name, value)


_SUBMODULES = ['core', 'waveform_capture']
_OWNERS = {'logger': 'waveform_capture', 'WaveformCapture': 'waveform_capture', 'SAMPLE_RATE': 'core', 'BYTES_PER_SAMPLE': 'core', 'BLOCK_MS': 'core', 'BLOCK_FRAMES': 'core', 'BLOCK_BYTES': 'core', 'TAIL_DRAIN_MAX_BLOCKS': 'core', '_fionread_bytes': 'core', 'ANCHOR_SEEK_SNAP_MS': 'core', '_LinuxLoopbackStream': 'core', 'rms_value': 'core', 'rms_stereo': 'core', 'block_index_for': 'core'}
_sys.modules[__name__].__class__ = _SplitPackage
