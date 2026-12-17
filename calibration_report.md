# Calibration report (D-582) - key/BPM analysis on four corpora

Production code: `daemon/daemon/analysis.py` (RING_SEC=10.0 unchanged, BPM range 60..240 unchanged,
stride 500 ms, per-track = majority of the 10 s window estimates). All audio processed in-memory
only (zip/tar via BytesIO, ffmpeg pipe); no audio files are committed or written by the committed
harness (`daemon/tools/calibrate_datasets.py`). Local download cache `calibration_cache/` is gitignored.

Datasets: own archive (16 WAV, feature_manifest.json); GiantSteps+ (Zenodo DOI 10.5281/zenodo.1095691,
CC BY-SA 4.0, md5-verified); GTZAN (1000 x 30 s, keys Li & Chan - relative-major convention, tempo
after Lerch); Extended Ballroom (4180 previews, Marchand & Peeters ISMIR 2016 LBD).

## Metrics (final code, D-582)

```jsonl
{"korpus": "13-songs", "n_tracks": 16, "coverage_bpm": 1.0, "coverage_key": 1.0, "bpm_exact": 0.75, "bpm_within_2": 0.75, "bpm_within_3": 0.75, "key_exact": 0.4375, "key_confusions": [{"from": "9B", "to": "6A", "count": 3}, {"from": "12B", "to": "1B", "count": 1}, {"from": "12B", "to": "9A", "count": 1}, {"from": "7B", "to": "4A", "count": 1}, {"from": "11B", "to": "8A", "count": 1}, {"from": "4B", "to": "1A", "count": 1}, {"from": "2B", "to": "11A", "count": 1}], "notes": "errors=0; per-track=majority of 10s-window estimates (stride 500ms); bpm_exact=|d|<=1; expected bpm per bpm_tendency (faster->2b/1.5b if in range)"}
{"korpus": "giantsteps-plus", "n_tracks": 536, "coverage_bpm": 1.0, "coverage_key": 1.0, "bpm_exact": 0.7799, "bpm_within_2": 0.7817, "bpm_within_3": 0.7836, "key_exact": 0.5079, "key_confusions": [{"from": "5A", "to": "6A", "count": 9}, {"from": "4A", "to": "7B", "count": 7}, {"from": "9A", "to": "9B", "count": 6}, {"from": "9A", "to": "12B", "count": 5}, {"from": "7A", "to": "8A", "count": 5}, {"from": "10A", "to": "12B", "count": 5}, {"from": "9B", "to": "6A", "count": 5}, {"from": "7A", "to": "7B", "count": 5}, {"from": "4A", "to": "5A", "count": 5}, {"from": "8B", "to": "6A", "count": 4}, {"from": "10A", "to": "11A", "count": 4}, {"from": "6A", "to": "7B", "count": 4}], "notes": "errors=0; per-track=majority of 10s-window estimates (stride 500ms); bpm_exact=|d|<=1; dataset labels are fitting"}
{"korpus": "gtzan", "n_tracks": 999, "coverage_bpm": 0.998, "coverage_key": 0.998, "bpm_exact": 0.3811, "bpm_within_2": 0.4714, "bpm_within_3": 0.5065, "key_exact": 0.2678, "key_confusions": [{"from": "8B", "to": "8A", "count": 42}, {"from": "5B", "to": "5A", "count": 29}, {"from": "6B", "to": "6A", "count": 25}, {"from": "10B", "to": "10A", "count": 25}, {"from": "7B", "to": "7A", "count": 22}, {"from": "9B", "to": "9A", "count": 19}, {"from": "9B", "to": "10B", "count": 17}, {"from": "2B", "to": "2A", "count": 16}, {"from": "8B", "to": "9B", "count": 16}, {"from": "6B", "to": "7B", "count": 15}, {"from": "8B", "to": "11B", "count": 14}, {"from": "4B", "to": "4A", "count": 13}], "notes": "errors=1; per-track=majority of 10s-window estimates (stride 500ms); bpm_exact=|d|<=1; dataset labels are fitting; key labels are relative-major (Li & Chan convention)"}
{"korpus": "extended-ballroom", "n_tracks": 4180, "coverage_bpm": 1.0, "coverage_key": 1.0, "bpm_exact": 0.4514, "bpm_within_2": 0.5206, "bpm_within_3": 0.5593, "key_exact": null, "key_confusions": [], "notes": "errors=0; per-track=majority of 10s-window estimates (stride 500ms); bpm_exact=|d|<=1; dataset labels are fitting; no key annotations in this corpus"}
```

Baseline (D-581 code, same scan method) for comparison: 13-songs bpm_within_3=0.750 key_exact=0.4375;
giantsteps-plus bpm_within_3=0.832 key_exact=0.508; gtzan bpm_within_3=0.484 key_exact=0.268;
extended-ballroom bpm_within_3=0.550 (no key labels). Combined bpm_within_3 over all 5731 tracks:
baseline 0.566 -> final 0.572; coverage ~1.0 everywhere, unchanged.

## Error classes (baseline scan)

- BPM: octave/metric errors dominate (double_time / half_time / triplet), esp. GTZAN pop+hiphop
  (double_time) and Ballroom Quickstep/Jive (half_time vs label); drift on classical/jazz.
- Key: parallel-mode and dominant confusions dominate; GTZAN labels are relative-major folded
  (Li & Chan), so a correct parallel-minor detection counts against key_exact there.

## Changes

```json
[
  {"file": "daemon/daemon/analysis.py",
   "change": "estimate_bpm_onset: candidate set {b,2b,b/2,3b/2,2b/3} of beat_track b0 EXPANDED (never shrunk) with local maxima of the full-range 60..240 autocorrelation grid at 0.5 BPM steps, filtered to >= GRID_PEAK_SHARE=0.9 of the grid max; selection rule and FUNDAMENTAL_STRENGTH_SHARE=0.7 unchanged; estimate_key/KEY_PROFILE_SETS unchanged (ablated, see below)",
   "delta_key_exact": 0.0,
   "delta_bpm_within_2": "gtzan +0.022, ballroom +0.008, 13-songs 0.0, giantsteps-plus -0.050 (trade-off: strong sub-b0 peaks at half/4-3 tempo steal DnB/Trance tracks; unfiltered peaks cost -0.15 there, 0.9 filter keeps it at -0.05 while keeping the dataset gains; combined corpus improves)",
   "delta_coverage": 0.0,
   "regressions_green": true},
  {"file": "daemon/tests/test_analysis.py",
   "change": "D-582 regression tests: off-grid tempos 137/173/211 BPM within +-3 (grid peaks), no false doubling at 84/120",
   "delta_key_exact": 0.0, "delta_bpm_within_2": 0.0, "delta_coverage": 0.0, "regressions_green": true},
  {"file": "daemon/tools/calibrate_datasets.py",
   "change": "new in-memory four-corpus calibration harness (zip/tar via BytesIO + ffmpeg pipe, soundfile fallback; writes only JSONL metrics, never audio)",
   "delta_key_exact": 0.0, "delta_bpm_within_2": 0.0, "delta_coverage": 0.0, "regressions_green": true}
]
```

Ablated and REJECTED (measured on the combined corpus, kept out because they regress):
profile weightings 1:1/3:1/1:2/single, cosine similarity, sqrt/log/L2 chroma transforms, CQT chroma
(all <= 2:1 STFT on key_exact), global major/minor prior (breaks the 24-tonality corpus),
share 0.8 (breaks the D-564 220 BPM click test), argmax/lowest selection, full-grid selection without
the beat_track anchor, unfiltered grid peaks (giantsteps-plus 0.83 -> 0.69).

## Final parameters

- RING_SEC = 10.0 (unchanged, D-568), BPM_MIN/MAX = 60.0/240.0 (unchanged, D-564)
- FUNDAMENTAL_STRENGTH_SHARE = 0.7 (unchanged; 0.8 breaks the D-564 220 BPM click test)
- BPM candidates = {b, 2b, b/2, 3b/2, 2b/3} of beat_track b0 PLUS local maxima of the 60..240
  autocorrelation grid at 0.5 BPM steps (D-582 expansion; set never shrunk); selection =
  highest-BPM candidate with ac >= 0.7 * max; parabolic refinement unchanged (D-564)
- KEY_PROFILE_SETS = 2:1 Krumhansl-Schmuckler / Temperley-Kostka-Payne, Pearson (unchanged;
  ablated against 1:1/3:1/1:2/single profiles, cosine, sqrt/log/L2 transforms, CQT chroma,
  major/minor priors - none beat 2:1 on the combined corpus)

## Regressions

D-564 (60..240 +-3, 75/150 octave pair, no false doubling at 120/84, D-582 off-grid tempos
137/173/211), D-528 (REFERENCE_MANIFEST + KNOWN_KEY_DEVIATIONS), D-569 (feature flags) all green.
