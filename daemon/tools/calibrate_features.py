"""D-580: calibration harness for the D-569 song-feature detection.

Loads the calibration archive (songs/*.wav + labels.txt + feature_manifest.json),
feeds every song through SongAccumulator in 100 ms blocks with block_idx exactly like
the capture read (daemon/tests/test_analysis.py::_feed_and_collect), and dumps per
song and per detection window the feature flags AND the raw metric dict
(detect_song_features(..., return_metrics=True)).

The archive is never committed; download it with --url (urllib.request.urlretrieve)
or point --archive-dir at an already extracted copy. No threshold is changed here -
this tool only measures.

Usage:
    python daemon/tools/calibrate_features.py \
        --url https://allfinanz-rosin.de/tmp/calibration.tar.gz --workdir /tmp/calibration \
        --out /tmp/calibration-out
    python daemon/tools/calibrate_features.py --archive-dir /tmp/calibration --out /tmp/calibration-out

Output per song: <out>/<song>.json (flags + metrics per window) and <out>/summary.csv.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import tarfile
import urllib.request
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
DAEMON_ROOT = TOOLS_DIR.parent
for p in (str(DAEMON_ROOT), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np  # noqa: E402

from daemon.analysis import SongAccumulator, _mono  # noqa: E402

ARCHIVE_URL = "https://allfinanz-rosin.de/tmp/calibration.tar.gz"
SAMPLE_RATE = 44100
BLOCK_SEC = 0.1  # 100 ms capture blocks (D-484)


def fetch_archive(url: str, workdir: Path) -> Path:
    """Download the archive via urllib.request.urlretrieve and extract it into workdir."""
    workdir.mkdir(parents=True, exist_ok=True)
    tgz = workdir / "calibration.tar.gz"
    urllib.request.urlretrieve(url, tgz)  # noqa: S310 - fixed, spec-pinned URL
    with tarfile.open(tgz, "r:gz") as tf:
        tf.extractall(workdir, filter="data")
    # the archive may extract flat or into a subdirectory
    if (workdir / "feature_manifest.json").is_file():
        return workdir
    for child in sorted(workdir.iterdir()):
        if (child / "feature_manifest.json").is_file():
            return child
    raise FileNotFoundError(f"no feature_manifest.json found under {workdir}")


def load_wav_mono(path: Path, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Load a WAV as mono float64 at the capture rate - soundfile first, ffmpeg decode
    (like test_analysis.py::_load_reference) as fallback."""
    try:
        import soundfile as sf

        data, sr = sf.read(str(path), dtype="float64", always_2d=True)
        if sr != sample_rate:
            import librosa

            data = librosa.resample(data.mean(axis=1), orig_sr=sr, target_sr=sample_rate)
            return np.asarray(data, dtype=np.float64)
        return _mono(data.reshape(-1), data.shape[1])
    except ImportError:
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "decoded.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(path), "-ar", str(sample_rate), "-ac", "1", str(out)],
                check=True, capture_output=True,
            )
            import librosa

            y, _sr = librosa.load(str(out), sr=sample_rate, mono=True)
            return y


def analyze_song(wav_path: Path, sample_rate: int = SAMPLE_RATE) -> dict:
    """Feed one song in 100 ms blocks with block_idx (exactly like _feed_and_collect) and
    collect per-window flags and raw metrics. Returns the per-song result dict."""
    mono = load_wav_mono(wav_path, sample_rate)
    block = int(sample_rate * BLOCK_SEC)
    acc = SongAccumulator(sample_rate, collect_feature_metrics=True)
    windows: list[dict] = []
    flags_by_block: dict[int, list[str]] = {}
    for i, start in enumerate(range(0, mono.size, block)):
        acc.feed(mono[start : start + block], block_idx=i)
        for k, v in acc.take_feature_flags().items():
            flags_by_block[k] = v
        for k, m in acc.take_feature_metrics().items():
            windows.append({"center_block": k, "flags": flags_by_block.get(k, []), "metrics": m})
    final = acc.final_estimate()
    return {
        "file": wav_path.name,
        "duration_sec": round(mono.size / sample_rate, 3),
        "blocks": int(np.ceil(mono.size / block)),
        "final_estimate": final,
        "windows": windows,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="D-580 calibration harness: dump per-window feature flags and metrics per song")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", default=None, help=f"archive URL (default {ARCHIVE_URL})")
    src.add_argument("--archive-dir", default=None, help="already extracted archive directory")
    ap.add_argument("--workdir", default="/tmp/calibration", help="download/extract directory when --url is used")
    ap.add_argument("--out", required=True, help="output directory for per-song JSON and summary.csv")
    ap.add_argument("--only", default=None, help="optional comma-separated file name filter")
    args = ap.parse_args(argv)

    if args.archive_dir:
        archive = Path(args.archive_dir)
    else:
        archive = fetch_archive(args.url or ARCHIVE_URL, Path(args.workdir))
    songs_dir = archive / "songs"
    manifest_path = archive / "feature_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {"songs": []}

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    only = set(args.only.split(",")) if args.only else None

    wavs = sorted(songs_dir.glob("*.wav"))
    if only:
        wavs = [w for w in wavs if w.name in only]
    rows = []
    for wav in wavs:
        result = analyze_song(wav)
        dest = out / (wav.stem + ".json")
        dest.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
        n_flagged = sum(1 for w in result["windows"] if w["flags"])
        rows.append({
            "file": result["file"],
            "duration_sec": result["duration_sec"],
            "windows": len(result["windows"]),
            "flagged_windows": n_flagged,
            "flags": "|".join(sorted({f for w in result["windows"] for f in w["flags"]})),
            "bpm": result["final_estimate"].get("bpm"),
            "track_key": result["final_estimate"].get("track_key"),
            "track_mode": result["final_estimate"].get("track_mode"),
        })
        print(f"ok {result['file']}: {len(result['windows'])} windows, {n_flagged} flagged, bpm={rows[-1]['bpm']}")
    with (out / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["file", "duration_sec", "windows", "flagged_windows", "flags", "bpm", "track_key", "track_mode"])
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {len(rows)} song dumps + summary.csv to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
