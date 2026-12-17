"""D-582: offline dataset calibration harness for the daemon key/BPM analysis.

Scans external key/tempo datasets (GiantSteps+, GTZAN, Extended Ballroom) plus the own
calibration archive through the production SongAccumulator (100 ms blocks, 10 s ring
window, live estimate every 500 ms) and writes ONLY metric reports (JSONL/MD) - never
audio or PCM files.

In-memory rule (X-01/two-phase rule): archive members are read via zipfile/tarfile into
BytesIO and decoded with an ffmpeg PIPE (stdin -> stdout f64le into a numpy array); no
temporary audio file is ever created. `--cache-dir` may point at an already extracted,
gitignored local cache (calibration_cache/) for fast agent-side reruns - files are only
read, never written.

Usage:
    # build the three dataset manifests (metadata only) from archives in the cache dir
    python daemon/tools/calibrate_datasets.py --cache-dir calibration_cache --build-manifests
    # scan one corpus and append report lines to a JSONL
    python daemon/tools/calibrate_datasets.py --cache-dir calibration_cache --corpus giantsteps-plus --out report.jsonl
    # scan from inside the archives directly (fully in-memory, no extracted cache needed)
    python daemon/tools/calibrate_datasets.py --corpus giantsteps-plus --gs-audio calibration_cache/gs_audio.zip \
        --out report.jsonl

Datasets (see README "Calibration datasets and references"):
  GiantSteps+ EDM Key Dataset, DOI 10.5281/zenodo.1095691, CC BY-SA 4.0;
  GTZAN key labels Li & Chan (visal.cs.cityu.edu.hk), tempo after Lerch (marsyas.info/tempo);
  Extended Ballroom, Marchand & Peeters, ISMIR 2016 LBD.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
DAEMON_ROOT = TOOLS_DIR.parent
for p in (str(DAEMON_ROOT), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np  # noqa: E402

SAMPLE_RATE = 44100
WINDOW_SEC = 10.0  # D-568/D-582: the ring is the feature window; scan uses it as live window
STRIDE_BLOCKS = 5  # 500 ms stride

CAMELOT = {
    (0, 1): "8B", (7, 1): "9B", (2, 1): "10B", (9, 1): "11B", (4, 1): "12B", (11, 1): "1B",
    (6, 1): "2B", (1, 1): "3B", (8, 1): "4B", (3, 1): "5B", (10, 1): "6B", (5, 1): "7B",
    (9, 0): "8A", (4, 0): "9A", (11, 0): "10A", (6, 0): "11A", (1, 0): "12A", (8, 0): "1A",
    (3, 0): "2A", (10, 0): "3A", (5, 0): "4A", (0, 0): "5A", (7, 0): "6A", (2, 0): "7A",
}
TONIC = {"C": 0, "C#": 1, "Db": 1, "D": 2, "Eb": 3, "D#": 3, "E": 4, "F": 5, "F#": 6,
         "Gb": 6, "G": 7, "Ab": 8, "G#": 8, "A": 9, "Bb": 10, "A#": 10, "B": 11}
GTZAN_GENRES = ["blues", "classical", "country", "disco", "hiphop", "jazz", "metal", "pop", "reggae", "rock"]


def decode_ffmpeg_pipe(data: bytes, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Decode compressed audio bytes to mono float64 PCM fully in memory - soundfile via
    BytesIO first, ffmpeg PIPE (stdin -> stdout f64le) as fallback. The bytes and the PCM
    exist only in memory; no file is written (two-phase rule, D-582)."""
    try:
        import soundfile as sf

        arr, sr = sf.read(io.BytesIO(data), dtype="float64", always_2d=True)
        mono = arr.mean(axis=1)
        if sr != sample_rate:
            import librosa

            mono = librosa.resample(mono, orig_sr=sr, target_sr=sample_rate)
        return np.asarray(mono, dtype=np.float64)
    except Exception:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "f64le", "-ac", "1",
             "-ar", str(sample_rate), "pipe:1"],
            input=data, capture_output=True, check=True,
        )
        return np.frombuffer(proc.stdout, dtype=np.float64)


def decode_member_zip(zf: zipfile.ZipFile, name: str) -> np.ndarray:
    return decode_ffmpeg_pipe(zf.read(name))


def decode_file(path: Path) -> np.ndarray:
    """Read an already-cached audio file (read-only) and decode via pipe."""
    return decode_ffmpeg_pipe(path.read_bytes())


def parse_gs_key(s: str):
    s = s.strip().replace("_", " ").split("|")[0].strip()
    m = re.match(r"([A-G][b#^]?)\s+(.*)", s)
    if not m:
        return None
    tonic = m.group(1).replace("^", "b")
    rest = m.group(2).lower()
    if tonic not in TONIC or not rest or "other" in rest:
        return None
    mode = 0 if any(w in rest for w in ("minor", "dorian", "phrygian", "aeolian", "locrian")) else 1
    return TONIC[tonic], mode


def build_manifests(cache_dir: Path, out_dir: Path) -> None:
    """Build the three dataset manifests (JSON metadata only, no audio) from the cached
    archives: gs_audio.zip + gs_keys.zip + gs_meta.zip, gtzam_keys.zip + GTZAN tempo files,
    ballroom_v1.1.zip (XML annotations)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    # GiantSteps+
    zk = zipfile.ZipFile(cache_dir / "gs_keys.zip")
    zm = zipfile.ZipFile(cache_dir / "gs_meta.zip")
    keys = {}
    for n in zk.namelist():
        if n.startswith("keys_gs+/") and n.endswith(".txt"):
            keys[n.split("/")[1].split(" ", 1)[0]] = zk.read(n).decode("utf-8", "replace").strip()
    meta = {}
    for n in zm.namelist():
        if n.startswith("meta/") and n.endswith(".json"):
            tid = n.split("/")[1].split(" ", 1)[0].replace(".json", "")
            raw = zm.read(n).decode("utf-8", "replace")
            mb = re.search(r'"bpm":\s*([0-9.]+)', raw)
            mg = re.search(r'"genres":\s*\[\s*\{[^}]*?"name":\s*"([^"]+)"', raw)
            meta[tid] = (float(mb.group(1)) if mb else None, mg.group(1) if mg else "")
    za = zipfile.ZipFile(cache_dir / "gs_audio.zip")
    audio = {n.split("/")[1].split(" ", 1)[0]: n for n in za.namelist()
             if n.startswith("audio/") and n.lower().endswith(".mp3")}
    gs = []
    for tid, kstr in sorted(keys.items()):
        if tid not in meta or tid not in audio or meta[tid][0] is None:
            continue
        parsed = parse_gs_key(kstr)
        ki, mode = parsed if parsed else (None, None)
        gs.append({"corpus": "giantsteps-plus", "archive_member": audio[tid], "track_id": tid,
                   "bpm": meta[tid][0], "bpm_tendency": "fitting",
                   "expected_key_index": ki, "expected_mode": mode,
                   "expected_key_camelot": CAMELOT[(ki, mode)] if parsed else None,
                   "genre": meta[tid][1]})
    (out_dir / "manifest_giantsteps.json").write_text(json.dumps({"corpus": "giantsteps-plus", "songs": gs}, indent=1))
    # GTZAN (keys: Li & Chan groundkeys, relative-major convention -> mode major; tempo: per-track .bpm)
    zc = zipfile.ZipFile(cache_dir / "gtzam_keys.zip")
    gk = [int(x) for x in zc.read("GTZAN-keys/groundkeys.txt").decode().split()]
    tempo_dir = cache_dir / "gtzan_tempo" / "tempo"
    gt = []
    for i, ki in enumerate(gk):
        genre, idx = GTZAN_GENRES[i // 100], i % 100
        bpm = None
        bp = tempo_dir / f"gtzan_{genre}_{idx:05d}.bpm"
        if bp.exists():
            bpm = float(bp.read_text().split()[0])
        gt.append({"corpus": "gtzan", "track_id": f"{genre}.{idx:05d}", "genre": genre,
                   "bpm": bpm, "bpm_tendency": "fitting",
                   "expected_key_index": ki, "expected_mode": 1,
                   "expected_key_camelot": CAMELOT[(ki, 1)]})
    (out_dir / "manifest_gtzan.json").write_text(json.dumps({"corpus": "gtzan", "songs": gt}, indent=1))
    # Extended Ballroom (annotations from the XML; audio comes from the mirrored previews)
    zb = zipfile.ZipFile(cache_dir / "ballroom_v1.1.zip")
    root = ET.fromstring(zb.read("extendedballroom_v1.1.xml"))
    eb = []
    for style in root:
        for song in style.findall("song"):
            a = song.attrib
            eb.append({"corpus": "extended-ballroom", "track_id": a["id"], "style": style.tag,
                       "bpm": float(a["bpm"]), "bpm_tendency": "fitting",
                       "expected_key_index": None, "expected_mode": None, "expected_key_camelot": None})
    (out_dir / "manifest_ballroom.json").write_text(json.dumps({"corpus": "extended-ballroom", "songs": eb}, indent=1))
    print(json.dumps({"giantsteps-plus": len(gs), "gtzan": len(gt), "extended-ballroom": len(eb)}))


def build_own_manifest(cache_dir: Path, out_dir: Path) -> None:
    """Own calibration archive (tar.gz): read feature_manifest.json in-memory (tarfile +
    BytesIO, no extraction) into own_manifest.json (metadata only)."""
    tgz = cache_dir / "own_calibration.tar.gz"
    with tarfile.open(tgz, "r:gz") as tf:
        m = tf.extractfile("feature_manifest.json")
        manifest = json.loads(m.read().decode("utf-8"))
    (out_dir / "own_manifest.json").write_text(json.dumps(manifest, indent=1))


def audio_bytes_for(cache_dir: Path, corpus: str, song: dict, archives: dict) -> bytes | None:
    """Return the compressed audio bytes of one track - from an in-memory zip/tar archive
    (BytesIO) or from the read-only extracted cache. Never writes anything."""
    if corpus == "giantsteps-plus":
        if "gs_audio" in archives:
            return archives["gs_audio"].read(song["archive_member"])
        p = cache_dir / "gs_audio_x" / song["archive_member"]
        return p.read_bytes() if p.exists() else None
    if corpus == "gtzan":
        base = cache_dir / "gtzan_audio_full" / "genres" / "genres"
        p = base / song["genre"] / f"{song['track_id']}.wav"
        if p.exists():
            return p.read_bytes()
        tgz = cache_dir / "gtzan_audio_full" / "data" / "genres.tar.gz"
        if tgz.exists():
            with tarfile.open(tgz, "r:gz") as tf:
                m = tf.extractfile(f"genres/{song['genre']}/{song['track_id']}.wav")
                return m.read() if m else None
        return None
    if corpus == "extended-ballroom":
        p = cache_dir / "ballroom_mp3" / song["style"] / f"{song['track_id']}.mp3"
        return p.read_bytes() if p.exists() else None
    if corpus == "13-songs":
        tgz = cache_dir / "own_calibration.tar.gz"
        with tarfile.open(tgz, "r:gz") as tf:
            m = tf.extractfile(f"songs/{song['file']}")
            return m.read() if m else None
    return None


def scan_track(args_tuple):
    """Scan one track: decode (in-memory) -> SongAccumulator 100 ms blocks -> live estimate
    every STRIDE_BLOCKS blocks (10 s window) -> majority vote + final estimate."""
    import daemon.analysis as A

    corpus, song, data = args_tuple
    try:
        y = decode_ffmpeg_pipe(data)
        acc = A.SongAccumulator(SAMPLE_RATE, window_sec=WINDOW_SEC, min_sec=10.0)
        block = SAMPLE_RATE // 10
        win_bpms, win_keys = [], []
        for i, start in enumerate(range(0, y.size, block)):
            acc.feed(y[start:start + block])
            if (i + 1) % STRIDE_BLOCKS == 0 and acc._window_samples >= 10 * SAMPLE_RATE:
                le = acc.live_estimate()
                if le["bpm"] is not None:
                    win_bpms.append(le["bpm"])
                if le["track_key"] is not None:
                    win_keys.append((le["track_key"], le["track_mode"]))
        fin = acc.final_estimate()
        maj_bpm = float(Counter(round(b) for b in win_bpms).most_common(1)[0][0]) if win_bpms else None
        maj_key = Counter(win_keys).most_common(1)[0][0] if win_keys else None
        return {"corpus": corpus, "track_id": song.get("track_id") or song.get("file"),
                "group": song.get("genre") or song.get("style") or song.get("bpm_tendency") or "",
                "bpm_label": song.get("bpm") or song.get("spotify_bpm"),
                "bpm_tendency": song.get("bpm_tendency", "fitting"),
                "key_label": song.get("expected_key_camelot"),
                "bpm_full": fin["bpm"],
                "key_full": CAMELOT.get((fin["track_key"], fin["track_mode"])) if fin["track_key"] is not None else None,
                "bpm_maj": maj_bpm,
                "key_maj": CAMELOT.get(maj_key) if maj_key else None,
                "n_windows": len(win_bpms)}
    except Exception as e:  # noqa: BLE001 - report and continue
        return {"corpus": corpus, "track_id": song.get("track_id") or song.get("file"),
                "error": str(e)[:200]}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache-dir", type=Path, default=Path("calibration_cache"))
    ap.add_argument("--build-manifests", action="store_true")
    ap.add_argument("--corpus", choices=["giantsteps-plus", "gtzan", "extended-ballroom", "13-songs"])
    ap.add_argument("--gs-audio", type=Path, help="gs_audio.zip for fully in-memory GiantSteps+ scan")
    ap.add_argument("--out", type=Path, help="JSONL report output (metrics only)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if args.build_manifests:
        build_manifests(args.cache_dir, args.cache_dir)
        if (args.cache_dir / "own_calibration.tar.gz").exists():
            build_own_manifest(args.cache_dir, args.cache_dir)
        return
    if not args.corpus or not args.out:
        ap.error("--corpus and --out are required for scanning")
    if args.corpus == "13-songs":
        songs = json.loads((args.cache_dir / "own_manifest.json").read_text())["songs"]
    else:
        name = {"giantsteps-plus": "giantsteps", "gtzan": "gtzan", "extended-ballroom": "ballroom"}[args.corpus]
        songs = json.loads((args.cache_dir / f"manifest_{name}.json").read_text())["songs"]
    if args.limit:
        songs = songs[: args.limit]
    archives = {}
    if args.gs_audio:
        archives["gs_audio"] = zipfile.ZipFile(args.gs_audio)
    jobs = []
    for s in songs:
        data = audio_bytes_for(args.cache_dir, args.corpus, s, archives)
        if data is not None:
            jobs.append((args.corpus, s, data))
    from multiprocessing import Pool

    with Pool(args.workers) as pool:
        results = pool.map(scan_track, jobs, chunksize=2)
    with args.out.open("a") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    nerr = sum(1 for r in results if "error" in r)
    print(json.dumps({"corpus": args.corpus, "scanned": len(results), "errors": nerr}))


if __name__ == "__main__":
    main()
