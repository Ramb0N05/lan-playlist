# daemon/tools — calibration utilities (D-580)

Offline calibration tooling for the D-569 song-feature detection. Nothing here runs in
the daemon itself and no threshold of `daemon/analysis.py` is changed by these tools;
they only measure (`detect_song_features(..., return_metrics=True)`).

The calibration archive (`songs/*.wav`, `labels.txt`, `feature_manifest.json`) is never
committed (`daemon/tests/fixtures/audio/` is gitignored; keep the archive outside the
repo, e.g. `/tmp/calibration`).

## Setup

```bash
python daemon/tools/calibrate_features.py \
    --url https://allfinanz-rosin.de/tmp/calibration.tar.gz --workdir /tmp/calibration \
    --out /tmp/calibration-out
```

`--url` downloads the archive with `urllib.request.urlretrieve` into `--workdir` and
extracts it there; `--archive-dir /tmp/calibration` skips the download when the archive
is already extracted. Each song is decoded to mono 44.1 kHz (soundfile, ffmpeg fallback
like `test_analysis.py::_load_reference`), fed through `SongAccumulator` in 100 ms
blocks with `block_idx` (exactly like `_feed_and_collect`), and every detection window
is dumped as `<out>/<song>.json` (flags + raw metrics per window) plus `<out>/summary.csv`.

## Validate the manifest

```bash
python daemon/tools/validate_manifest.py --archive-dir /tmp/calibration
python daemon/tools/validate_manifest.py --archive-dir /tmp/calibration \
    --update /tmp/calibration/feature_manifest.enriched.json
```

Validates `feature_manifest.json` against `daemon/tests/fixtures/feature_manifest.schema.json`
and prints `{"songs": n, "labels": n, "errors": [...]}`. With `--update`, the Audacity
label export `labels.txt` (`start\tend\tlabel` in seconds) is converted to
`flag_ground_truth` block ranges in 100 ms blocks (start = floor(t/0.1),
end = ceil(t/0.1)-1; `zaag_microwave` -> `zaag`, `triplet_kick (single)` -> `triplet_kick`).

## Check the WAV format

```bash
python daemon/tools/check_wav_format.py --archive-dir /tmp/calibration
```

Every `songs/*.wav` must be 44100 Hz / 16-bit PCM / stereo (D-484); one line per file
(`ok ...` / `ERROR ...: reason`), exit code 1 on any mismatch.

## calibrate_datasets.py (D-582) — four-corpus key/BPM validation

Scans the external datasets (GiantSteps+ Zenodo DOI 10.5281/zenodo.1095691 CC BY-SA 4.0;
GTZAN with Li & Chan keys + Lerch tempo; Extended Ballroom Marchand & Peeters ISMIR 2016;
plus the own calibration archive) through the production `SongAccumulator` (100 ms blocks,
10 s ring window, live estimate every 500 ms) and writes ONLY metric reports (JSONL) —
never audio/PCM files: archive members are read via `zipfile`/`tarfile` into `BytesIO`
and decoded with an ffmpeg pipe (soundfile fallback), all in memory. The download cache
(`calibration_cache/`, gitignored) may hold the raw archives; `--cache-dir` reads them
read-only. Build label manifests with `--build-manifests`, scan with
`--corpus {giantsteps-plus|gtzan|extended-ballroom|13-songs} --out report.jsonl`.
Metrics and deltas: see `calibration_report.md` at the repo root.
