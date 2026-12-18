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

# Final run (D-590) - all four feature flags + BPM/key on the full 16-song corpus

Production code unchanged since D-589 (daemon 0.26.0): this run only measures and documents.
Scan: `daemon/tools/calibrate_features.py` over the calibration archive (16 WAV, loud),
10 s windows, stride 5 blocks (500 ms), window-center-block label assignment from `labels.txt`
(round(start*10)..round(end*10) blocks). Per-track BPM = majority of the 10 s window estimates
(production rule, D-582). Stratified held-out validation split (5/16, fixed by name): LIZARD (zaag),
Homicide (triplet_kick), Moment Of Creation (reverse_bass), Rip & Tear (metal_wall),
BFG Division Doom (zaag_absent negative control).

## Per-flag window-level metrics (full corpus, 7595 windows)

| flag | TP | FP | FN | TN | P | R | F1 | holdout P/R/F1 |
|---|---|---|---|---|---|---|---|---|
| zaag | 423 | 991 | 328 | 5843 | 0.299 | 0.563 | 0.391 | 0.205/0.452/0.283 |
| triplet_kick | 94 | 132 | 215 | 7144 | 0.416 | 0.304 | 0.351 | 0.457/0.431/0.444 |
| reverse_bass | 634 | 387 | 362 | 6202 | 0.621 | 0.637 | 0.629 | 0.760/0.634/0.691 |
| metal_wall | 788 | 555 | 387 | 5855 | 0.587 | 0.671 | 0.626 | 0.575/0.472/0.518 |

zaag_absent negative control (BFG scream windows): 0 FP / 296 TN (0 false positives).

Per-song recall on labeled windows (full corpus):

- zaag: Greazy Frog - GPF 49%, Krachador - Noiseflow 81%, LIZARD - Tiikay, JoNoize 45%, Numb - Rebelion, Vertile 37%, TURN ON THE MICROWAVE - Opgekonkerd, EQUAL2, Invaderz 68%, WALL OF TOZA - Rebellion, TOZA, Sovereign King 51%, Zaag Mania - RAYZEN 64%
- triplet_kick: Drilla Killa - Warface 0%, Homicide - Rejecta, Act of Rage 43%, WALL OF TOZA - Rebellion, TOZA, Sovereign King 40%
- reverse_bass: Heartbeat - Wildstylez 93%, Make It Loud Headhunterz Remix - Blutonium Boy, Headhunterz 50%, Moment Of Creation - Coone, Ambassador Inc 63%
- metal_wall: Du Hast - Rammstein 58%, Master Of Puppets - Metallica 80%, Rip & Tear - Mick Gordon 47%

## BPM / key per song (Soll/Ist)

| song | tendency | BPM soll | BPM ist | key soll | key ist | note |
|---|---|---|---|---|---|---|
| BFG Division Doom - Alex Terrible | faster | >213 (2b out of range, fundamental reported) | 233.0 | 2B | 11A | pinned key deviation |
| Drilla Killa - Warface | faster | 160.0 +-6 (documented exception) | 160.0 | 11A | 11A | exact; documented BPM exception |
| Du Hast - Rammstein | fitting | 125.0 +-2 | 125.0 | 9A | 9A | exact |
| Greazy Frog - GPF | fitting | 200.0 +-2 | 200.0 | 7B | 7B | exact |
| Heartbeat - Wildstylez | fitting | 150.0 +-2 | 150.0 | 3A | 3A | exact |
| Homicide - Rejecta, Act of Rage | fitting | 155.0 +-2 | 155.0 | 4B | 1A | pinned key deviation |
| Krachador - Noiseflow | fitting | 150.0 +-2 | 150.0 | 11A | 11A | exact |
| LIZARD - Tiikay, JoNoize | faster | ~184.0 (double-time) | 185.0 | 9A | 9A | exact |
| Make It Loud Headhunterz Remix - Blutonium Boy, Headhunterz | fitting | 150.0 +-2 | 150.0 | 9B | 6A | pinned key deviation |
| Master Of Puppets - Metallica | faster | ~210.0 (double-time) | 209.0 | 9A | 9A | exact |
| Moment Of Creation - Coone, Ambassador Inc | fitting | 150.0 +-2 | 150.0 | 9B | 6A | pinned key deviation |
| Numb - Rebelion, Vertile | fitting | 154.0 +-6 (documented exception) | 158.0 | 11A | 11A | exact; documented BPM exception |
| Rip & Tear - Mick Gordon | fitting | 216.0 +-2 | 216.0 | 11B | 8A | pinned key deviation |
| TURN ON THE MICROWAVE - Opgekonkerd, EQUAL2, Invaderz | faster | 150.0 +-6 (documented exception) | 150.0 | 12B | 1B | pinned key deviation; documented BPM exception |
| WALL OF TOZA - Rebellion, TOZA, Sovereign King | fitting | 160.0 +-2 | 160.0 | 9B | 6A | pinned key deviation |
| Zaag Mania - RAYZEN | fitting | 160.0 +-2 | 160.0 | 12B | 9A | pinned key deviation |

BPM: 16/16 within the bpm_tendency bands (fitting +-2, faster = double-time in range, documented
exceptions Numb +3.5 and MICROWAVE/Drilla Killa with 2b > 240). Key exact 8/16; the other 8 are exactly
the pinned CALIBRATION_KEY_DEVIATIONS (parallel-mode/dominant confusions, D-581) - no unpinned miss.

## D-570 majority merge + D-571 energy anchors (simulated over all 16 songs)

Per-block flags (window flags on the center block) merged with the production `majority_flags`
(single measurement and a simulated identical revalidation measurement - identical result, strict
majority of one measurement is the measurement itself). Energy recomputed with the production
`compute_track_metrics` on the merged flags: metal_wall rows are exempt (energy unchanged, anchor
70-85), tekk-share rows move monotonically by ENERGY_FEATURE_MAX_ADJUST*(2*tekk_share-1).
Anchors verified against `backend/tests/test_track_metrics.py` (30 passed): zaag-heavy uptempo 210 BPM
-> energy 90-95, tekk-gate row with flag data but no tekk flags -> below its pure D-564 pulse score,
metal/hardrock with metal_wall -> unchanged 70-85, altrow (feature_flags NULL) -> unchanged.
D-570 persistence/merge tests `test_waveform_recording.py -k d570`: 8 passed.
