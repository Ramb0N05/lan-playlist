"""D-580: format checker for the calibration archive's songs/*.wav.

Production captures 44100 Hz / 16-bit / stereo in 100 ms blocks (D-484); every archive
song must match that format exactly, otherwise the harness results would not transfer
to the daemon. Checks per file via soundfile (fallback: the stdlib wave module, then
ffprobe). Non-matching files are rejected with a clear English error message.

Usage:
    python daemon/tools/check_wav_format.py --archive-dir /tmp/calibration
    python daemon/tools/check_wav_format.py --songs-dir /tmp/calibration/songs

Prints one line per song: "ok <file>" or "ERROR <file>: <reason>"; exit code 1 if any
file fails.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

EXPECTED_RATE = 44100
EXPECTED_CHANNELS = 2
EXPECTED_BITS = 16  # PCM s16le (D-484)


def check_wav(path: Path) -> str | None:
    """Return None when the file matches 44100 Hz / 16-bit PCM / stereo, else the reason."""
    try:
        import soundfile as sf

        info = sf.info(str(path))
        if info.samplerate != EXPECTED_RATE:
            return f"sample rate {info.samplerate} != {EXPECTED_RATE}"
        if info.channels != EXPECTED_CHANNELS:
            return f"channels {info.channels} != {EXPECTED_CHANNELS}"
        if info.subtype != "PCM_16":
            return f"subtype {info.subtype} is not 16-bit PCM (PCM_16)"
        return None
    except ImportError:
        pass
    try:
        import wave

        with wave.open(str(path), "rb") as w:
            if w.getframerate() != EXPECTED_RATE:
                return f"sample rate {w.getframerate()} != {EXPECTED_RATE}"
            if w.getnchannels() != EXPECTED_CHANNELS:
                return f"channels {w.getnchannels()} != {EXPECTED_CHANNELS}"
            if w.getsampwidth() * 8 != EXPECTED_BITS:
                return f"sample width {w.getsampwidth() * 8} bit != {EXPECTED_BITS} bit"
            return None
    except Exception as exc:  # not a plain PCM WAV -> try ffprobe as last resort
        import shutil
        import subprocess

        if shutil.which("ffprobe") is None:
            return f"unreadable WAV ({exc}) and ffprobe unavailable"
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=sample_rate,channels,bits_per_sample,codec_name", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True,
        )
        if out.returncode != 0:
            return f"ffprobe failed: {out.stderr.strip()}"
        parts = out.stdout.strip().split(",")
        codec, bits, channels, rate = (parts + ["?"] * 4)[:4]
        if rate != str(EXPECTED_RATE):
            return f"sample rate {rate} != {EXPECTED_RATE}"
        if channels != str(EXPECTED_CHANNELS):
            return f"channels {channels} != {EXPECTED_CHANNELS}"
        if codec != "pcm_s16le" or bits not in ("16", ""):
            return f"codec {codec} bits {bits} is not 16-bit PCM (pcm_s16le)"
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="D-580: check songs/*.wav for 44100 Hz / 16-bit PCM / stereo (D-484)")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--archive-dir", help="extracted archive dir (uses its songs/ subdirectory)")
    src.add_argument("--songs-dir", help="directory with the .wav files")
    args = ap.parse_args(argv)

    songs_dir = Path(args.songs_dir) if args.songs_dir else Path(args.archive_dir) / "songs"
    wavs = sorted(songs_dir.glob("*.wav"))
    if not wavs:
        print(f"ERROR no .wav files found in {songs_dir}")
        return 1
    failed = 0
    for wav in wavs:
        reason = check_wav(wav)
        if reason is None:
            print(f"ok {wav.name}")
        else:
            failed += 1
            print(f"ERROR {wav.name}: {reason}")
    print(f"{len(wavs) - failed}/{len(wavs)} files ok")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
