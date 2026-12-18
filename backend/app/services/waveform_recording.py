"""D-472/D-484: storage and merge logic for daemon-recorded waveforms (mode "daemon").

The daemon captures one per-channel RMS pair [l, r] per BLOCK_MS = 100 ms block of
the loopback stream (D-484) and transports (since the last waveform_ack) pairs
(block_index, [l, r]) inside the heartbeat. Block indices are mapped via
progress_ms on the daemon, so seeks land in the right block. Merge rules:
double-sends deduplicate (same block_index keeps its first value - a seek backwards
never overwrites existing values), the row is event-scoped (PK event_id +
spotify_track_id) and finalized on track change/stop to "complete" only when every
expected raster index 0..ceil(duration_ms/block_ms)-1 is stored (D-534: 100%
coverage, not a block count), else "partial".

Legacy rows (D-484 migration: block_ms = 1000, one mono float per second) are
upsampled on read - every value is repeated 10x and upmixed to [v, v] - so all
read paths (live_waveform, recordings_map) always deliver 100 ms stereo data.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import TrackWaveformRecording
from ..timeutil import to_iso

logger = logging.getLogger(__name__)

BLOCK_MS = 100  # D-484: capture/grid block size in ms (legacy rows: 1000)
LEGACY_BLOCK_MS = 1000

# D-497 (A3 thresholds, RMS scale 0..1): measurable criteria for a play that is
# "mostly silence or noise" - all samples of such a play are discarded
SILENCE_FLOOR = 0.02  # block level (mean of l, r) below this counts as silent
SILENCE_SHARE = 0.90  # share of silent blocks at/above which a play is "mostly silent"
# D-522 (aendert D-497 A3): the noise clause must not catch mastered songs - a loud,
# heavily compressed master still shows a small but nonzero 100 ms RMS dynamic range
# (p90 - p10 in the 0.01..0.03 band), so only an essentially FLAT loud signal
# (p90 - p10 <= 0.01) counts as noise now; the former 0.03 threshold discarded the
# complete play of most mastered songs and the wave never completed
NOISE_DYN_RANGE = 0.01  # p90 - p10 of block levels at/below which a play is flat
NOISE_MEAN_LEVEL = 0.03  # ...and the mean level at/above which flat = noise
# D-548 (aendert D-497/D-535): BLOCK_DEVIATION_THRESHOLD is gone - a revalidation
# block's deviation from the stored value no longer marks revalidation_pending; every
# re-measured value of a stored block enters the per-block history (seeded with the
# stored value) and the stored value takes the merged result (2 -> mean, 3+ ->
# median). revalidation_pending now arises ONLY from raster indices still missing
# after the play.

# D-534: "complete" requires 100% coverage of the expected 100 ms block raster
# (indices 0..ceil(duration_ms/block_ms)-1); the coverage gate below which a
# thrice-played song still gets a full re-record instead of a gap refetch is
# duration-dependent since D-562 (see min_coverage_gate)
# D-562 (aendert D-534): coverage gate per song length - short songs (< 2 min)
# clear revalidation at 95% coverage, longer songs keep the 98% guarantee
SHORT_SONG_MS = 120000  # D-562: songs shorter than this count as "short"
SHORT_SONG_COVERAGE_GATE = 0.95  # D-562: coverage gate for short songs
COVERAGE_GATE = 0.98  # D-562: coverage gate for songs >= SHORT_SONG_MS


def min_coverage_gate(duration_ms: int | None) -> float:
    """D-562: the coverage gate a row must reach - SHORT_SONG_COVERAGE_GATE (0.95)
    when duration_ms < SHORT_SONG_MS (120000), else COVERAGE_GATE (0.98). Used by
    recording_mode (gap refetch vs full re-record) and by the R1/R4 pending rules."""
    if duration_ms is not None and int(duration_ms) < SHORT_SONG_MS:
        return SHORT_SONG_COVERAGE_GATE
    return COVERAGE_GATE
# D-547 (aendert D-535): BPM_REVALIDATION_THRESHOLD is gone - a full_revalidation play's
# final BPM no longer compares against the baseline with a hard threshold; every final
# value enters the measurement history and the row takes the merged value (2 -> mean,
# 3+ -> median). Only a tonality change still marks revalidation_pending there.

# D-519 (aendert D-499/D-505/D-511): BPM and tonality are NO LONGER estimated in the
# backend from the RMS blocks - the daemon evaluates them from the PCM (numpy, chroma
# vs Krumhansl-Schmuckler profiles + onset-autocorrelation BPM, daemon/analysis.py)
# and transports only the evaluated values (track_key/track_mode/bpm) in the
# heartbeat; they are stored on the recording row (set_analysis) and served from there.

# D-549: intro window for the bossfight boost - blocks 0..49 = the first 5 s
INTRO_WINDOW_BLOCKS = 50

# D-560 (R1): pending=0 gate after a full_revalidation play - the clear condition
# needs an unchanged tonality, a final BPM within this distance of the baseline BPM
# (or identical), and coverage >= min_coverage_gate (D-562); a failed BPM condition
# never sets pending itself, it only blocks the clear (the raster rule decides then)
REVALIDATION_BPM_CLEAR_MAX_DIFF = 3.0  # D-560: max |final_bpm - baseline_bpm| for a clear

# D-563 (R4): noise gate at full_revalidation - a block index is "affected" when its
# newly measured level differs from the stored one by more than this absolute amount;
# a run of at least NOISE_TRIGGER_CONSECUTIVE_BLOCKS consecutive affected indices
# triggers the gate; while noise_pending_count < NOISE_PENDING_CAP the affected blocks
# are discarded and pending is set only when the coverage falls below the D-562 gate
FULL_REVALIDATION_NOISE_ABS_DIFF = 0.25  # D-563: absolute block-level diff that marks a block
NOISE_TRIGGER_CONSECUTIVE_BLOCKS = 3  # D-563: run length of affected indices that triggers
NOISE_PENDING_CAP = 2  # D-563: after this many discards the gate never sets pending again

# D-564 (R5): pulse term of the energy score + tekk gate. A track counts as tekk when
# its daemon-reported BPM reaches TEKK_MIN_BPM AND the block-level series shows a
# real beat pulse (pulse_score >= TEKK_MIN_PULSE, calibrated against the fixtures in
# backend/tests/test_track_metrics.py - metal/hardrock fixtures must NOT pass it).
# Tekk energy uses the pulse instead of the dynamic range:
#   energy_score = clamp(round(70*loud + 30*pulse - 20*sil), 0, 100)
# All other tracks (incl. metal/hardrock and bpm=None) keep the D-549 formula shape
# with a recalibrated dynamics divisor so that 10-13 dB block-dynamic masters land
# in 70-85 (D-549's divisor 40 scored them ~61-64)
TEKK_MIN_BPM = 145.0  # D-564: BPM at/above which the pulse gate applies
TEKK_MIN_PULSE = 0.6  # D-564: min normalized autocorrelation strength at the beat lag;
# calibrated on the test_track_metrics.py fixtures: tekk fixtures score 0.75-0.90,
# the metal fixture (bpm 150, no pulse) scores 0.0 - so the gate separates them safely
PULSE_MIN_BLOCKS = 20  # D-564: min stored blocks for a pulse estimate (2 s of audio);
# a shorter series cannot resolve even one double-beat lag at slow tempos, so
# pulse_score returns None below this (and when 2*lag exceeds the series)
ENERGY_LOUD_WEIGHT = 70.0  # D-549/D-564: weight of the loudness term
ENERGY_DYN_WEIGHT = 30.0  # D-549/D-564: weight of the dynamics/pulse term
ENERGY_SIL_WEIGHT = 20.0  # D-549/D-564: weight subtracted for the silence share
DYNAMICS_DIVISOR_DB = 15.0  # D-564 (aendert D-549's 40): 10-13 dB block dynamics -> 0.67-0.87
LOUD_FULL_SCALE_DBFS = 60.0  # D-549: loud = clamp((median_dbfs + 60)/60, 0, 1)

# D-570: per-block song-feature flags (mirrors the daemon's D-569 flag names; the backend
# never sees PCM, only these evaluated values). FEATURE_FLAGS_NONE marker: a row whose
# feature_flags column is NULL has NO flag data (written by a daemon before this feature
# version) and behaves unchanged; a non-NULL value (including "{}") means flag data present.
FEATURE_FLAGS = ("zaag", "triplet_kick", "reverse_bass", "metal_wall")

# D-571 (F4): energy integration from the persisted flags. tekk_share = min(1, sum of the
# three tekk shares zaag/triplet_kick/reverse_bass over all stored blocks); the energy score
# is adjusted by ENERGY_FEATURE_MAX_ADJUST * (2*tekk_share - 1) - monotonically rising
# boost with growing tekk shares, monotonically falling penalty with their absence (a row
# WITH flag data but none of the three flags is measurably penalized). Rows with
# metal_share > 0 take the D-600 metal boost instead; rows without flag data (NULL)
# are unchanged.
ENERGY_FEATURE_MAX_ADJUST = 10.0  # D-571: max |adjust| of the energy score (points)

# D-600 (aendert D-571): metal_wall BOOSTS the energy score instead of the D-571 exemption.
# metal_share = share of the stored blocks carrying metal_wall among all stored blocks (rows
# with flag data only; feature_flags None stays unchanged); the boost
# ENERGY_METAL_MAX_ADJUST * metal_share is monotone in metal_share and hard-capped at
# ENERGY_METAL_CAP - rows with metal_share > 0 can never reach 96-100. Calibrated on the
# test_track_metrics.py fixtures: metal/hardrock (D-564 base 75-76) with metal_wall on all
# blocks land at 90-91, near the cap.
ENERGY_METAL_MAX_ADJUST = 15.0  # D-600: max metal boost (points) at metal_share = 1.0
ENERGY_METAL_CAP = 95  # D-600: hard cap of the energy score for rows with metal_share > 0


def pulse_score(blocks: dict[int, list[float]], bpm: float | None) -> float | None:
    """D-564 (R5): normalized autocorrelation strength of the block-level series at
    the beat-implied lag. lag_blocks = 600.0 / bpm (fractional, linearly interpolated
    between the neighboring integer lags); the lag and the double lag (2x) are both
    evaluated and the maximum wins, clamped to 0..1. The series is the stored block
    levels in index order. Returns None when bpm is None/invalid or fewer than
    PULSE_MIN_BLOCKS blocks are stored (a shorter series cannot resolve even one
    double-beat lag at slow tempos); a perfectly flat series scores 0.0 (no pulse)."""
    import math

    if bpm is None:
        return None
    try:
        bpm = float(bpm)
    except (TypeError, ValueError):
        return None
    if bpm <= 0.0:
        return None
    levels = [block_level(blocks[i]) for i in sorted(blocks)]
    n = len(levels)
    lag = 600.0 / bpm
    if n < PULSE_MIN_BLOCKS or n <= int(2.0 * lag) + 1:
        return None
    mean = sum(levels) / n
    e = [v - mean for v in levels]
    denom = sum(v * v for v in e)
    if denom <= 0.0:
        return 0.0  # flat series -> no pulse
    max_lag = int(math.ceil(2.0 * lag)) + 1
    ac = [sum(e[k] * e[k + l] for k in range(n - l)) / denom for l in range(max_lag + 1)]

    def ac_at(x: float) -> float:
        i = int(math.floor(x))
        f = x - i
        if 0 <= i and i + 1 < len(ac):
            return ac[i] * (1.0 - f) + ac[i + 1] * f
        if 0 <= i < len(ac):
            return ac[i]
        return 0.0

    return max(0.0, min(1.0, max(ac_at(lag), ac_at(2.0 * lag))))


def compute_track_metrics(blocks: dict[int, list[float]], bpm: float | None = None, feature_flags: dict[int, list[str]] | None = None) -> dict:
    """D-549 (aendert D-564, D-570/D-571): track metrics computed EXCLUSIVELY from the raw stored
    [l, r] RMS blocks (0..1 per channel, never from normalized 0..255 display values
    or api-mode buckets); bpm is the daemon-reported tempo of the recording row.
    D-571/D-600 (F4): feature_flags = {block_idx: [flags]} of the row (None = no flag data ->
    unchanged, altrow exemption). With flag data present: the tekk shares
    zaag/triplet_kick/reverse_bass over all stored blocks adjust the energy score by
    ENERGY_FEATURE_MAX_ADJUST * (2*mean_share - 1) (boost monotone in the shares, penalty
    monotone falling with their absence); metal_share > 0 takes the D-600 metal boost
    ENERGY_METAL_MAX_ADJUST * metal_share instead, hard-capped at ENERGY_METAL_CAP (95).

    - block dBFS = 20*log10((l+r)/2); a block level <= 0 yields no dBFS value
    - a non-silent block has level >= SILENCE_FLOOR
    - median_dbfs: median of the dBFS values of the non-silent blocks; if there are none,
      the median over ALL present blocks; no blocks at all -> None
    - dynamics_db: p90 - p10 of the dBFS values of the non-silent blocks; none -> None
    - silence_share: share of the present blocks with level < SILENCE_FLOOR (0..1);
      no blocks -> None
    - intro_peak_db: maximum dBFS of the blocks 0..INTRO_WINDOW_BLOCKS-1 (first 5 s);
      no values in the window -> None
    - energy_score: deterministic integer 0..100 (None without data), monotonic in its
      inputs - higher median_dbfs -> higher score, higher dynamics/pulse -> higher
      score, higher silence_share -> lower score. Common terms:
        loud = clamp((median_dbfs + LOUD_FULL_SCALE_DBFS) / LOUD_FULL_SCALE_DBFS, 0, 1)
        sil  = clamp(silence_share, 0, 1)
      D-564 tekk branch (bpm >= TEKK_MIN_BPM and pulse_score >= TEKK_MIN_PULSE), the
      pulse replaces the dynamic range:
        energy_score = clamp(round(70*loud + 30*pulse - 20*sil), 0, 100)
      general branch (all other tracks incl. metal/hardrock and bpm=None), D-549
      formula shape with the D-564 dynamics divisor (metal/hardrock 10-13 dB block
      dynamics calibrated into 70-85):
        dyn  = clamp((dynamics_db or 0) / DYNAMICS_DIVISOR_DB, 0, 1)
        energy_score = clamp(round(70*loud + 30*dyn - 20*sil), 0, 100)
    """
    import math

    present = [block_level(pair) for pair in blocks.values()]
    if not present:
        return {"median_dbfs": None, "dynamics_db": None, "silence_share": None, "energy_score": None, "intro_peak_db": None}
    dbfs_all = [20.0 * math.log10(lv) for lv in present if lv > 0]
    non_silent = [lv for lv in present if lv >= SILENCE_FLOOR]
    dbfs_non_silent = [20.0 * math.log10(lv) for lv in non_silent if lv > 0]
    if dbfs_non_silent:
        median_dbfs = float(statistics.median(dbfs_non_silent))
    elif dbfs_all:
        median_dbfs = float(statistics.median(dbfs_all))
    else:
        median_dbfs = None
    if dbfs_non_silent:
        s = sorted(dbfs_non_silent)
        dynamics_db = _percentile(s, 0.9) - _percentile(s, 0.1)
    else:
        dynamics_db = None
    silence_share = sum(1 for lv in present if lv < SILENCE_FLOOR) / len(present)
    intro = [20.0 * math.log10(block_level(blocks[i])) for i in range(INTRO_WINDOW_BLOCKS) if i in blocks and block_level(blocks[i]) > 0]
    intro_peak_db = max(intro) if intro else None
    if median_dbfs is None or silence_share is None:
        energy_score = None
    else:
        loud = max(0.0, min(1.0, (median_dbfs + LOUD_FULL_SCALE_DBFS) / LOUD_FULL_SCALE_DBFS))
        sil = max(0.0, min(1.0, silence_share))
        pulse = pulse_score(blocks, bpm)
        if (
            bpm is not None
            and float(bpm) >= TEKK_MIN_BPM
            and pulse is not None
            and pulse >= TEKK_MIN_PULSE
        ):
            # D-564 tekk branch: 70 loud + 30 pulse - 20 silence
            energy_score = int(max(0, min(100, round(ENERGY_LOUD_WEIGHT * loud + ENERGY_DYN_WEIGHT * pulse - ENERGY_SIL_WEIGHT * sil))))
        else:
            # D-549/D-564 general branch: 70 loud + 30 dynamics (recalibrated divisor) - 20 silence
            dyn = max(0.0, min(1.0, ((dynamics_db or 0.0)) / DYNAMICS_DIVISOR_DB))
            energy_score = int(max(0, min(100, round(ENERGY_LOUD_WEIGHT * loud + ENERGY_DYN_WEIGHT * dyn - ENERGY_SIL_WEIGHT * sil))))
        # D-571/D-600 (F4): feature-flag adjustment of the energy score (None = no flag data -> unchanged)
        if feature_flags is not None and energy_score is not None:
            n = len(blocks)
            shares = {
                f: (sum(1 for i in blocks if f in (feature_flags.get(i) or [])) / n if n else 0.0)
                for f in FEATURE_FLAGS
            }
            if shares["metal_wall"] > 0.0:
                # D-600: metal boost instead of the D-571 exemption - monotone in
                # metal_share, hard cap: metal rows never reach 96-100
                energy_score = int(max(0, min(ENERGY_METAL_CAP, round(energy_score + ENERGY_METAL_MAX_ADJUST * shares["metal_wall"]))))
            else:
                tekk_share = min(1.0, shares["zaag"] + shares["triplet_kick"] + shares["reverse_bass"])
                energy_score = int(max(0, min(100, round(energy_score + ENERGY_FEATURE_MAX_ADJUST * (2.0 * tekk_share - 1.0)))))
    return {
        "median_dbfs": median_dbfs,
        "dynamics_db": dynamics_db,
        "silence_share": silence_share,
        "energy_score": energy_score,
        "intro_peak_db": intro_peak_db,
    }


def _apply_metrics(row: TrackWaveformRecording, blocks: dict[int, list[float]], now: datetime) -> dict:
    """D-549 (aendert D-564, D-570/D-571): recompute the track metrics IN FULL from the stored
    raw blocks (never incrementally) and store them on the recording row; the daemon-reported
    row.bpm feeds the D-564 pulse/tekk term and the persisted row.feature_flags (D-570, parsed)
    feed the D-571 feature adjustment of the energy score. Returns the metrics dict."""
    metrics = compute_track_metrics(blocks, bpm=row.bpm, feature_flags=_load_flags(row))
    row.median_dbfs = metrics["median_dbfs"]
    row.dynamics_db = metrics["dynamics_db"]
    row.silence_share = metrics["silence_share"]
    row.energy_score = metrics["energy_score"]
    row.intro_peak_db = metrics["intro_peak_db"]
    row.updated_at = to_iso(now)
    return metrics


def mirror_metrics_to_cache(db: Session, event_id: int, track_id: str, now: datetime | None = None) -> None:
    """D-549: mirror the recording row's metrics into TrackCache. Across several
    full_revalidation runs the stored value is the per-field MEDIAN over the measurement
    history (metrics_history JSON, pattern of D-535 analysis_history); once the
    recording reaches status complete the history is dropped and only the latest value
    remains. The newest value is always the valid one for display and logic."""
    from ..models import TrackCache

    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None or row.energy_score is None and row.median_dbfs is None:
        return
    cache = db.get(TrackCache, track_id)
    if cache is None:
        cache = TrackCache(spotify_track_id=track_id, title=track_id, artist="", duration_ms=0, fetched_at=to_iso(now))
        db.add(cache)
        db.flush()
    # "complete" is a status set at finalize - during a full_revalidation the coverage may
    # already be 1.0 while the status is still partial/growing, and the history must keep
    # accumulating there (dropped only once the row actually reaches status complete)
    complete = row.status == "complete"
    if complete:
        # history dropped at complete: only the latest (current row) values remain
        cache.median_dbfs = row.median_dbfs
        cache.dynamics_db = row.dynamics_db
        cache.silence_share = row.silence_share
        cache.energy_score = row.energy_score
        cache.intro_peak_db = row.intro_peak_db
        if cache.metrics_history and cache.metrics_history != "{}":
            cache.metrics_history = "{}"
        cache.fetched_at = to_iso(now)
        db.flush()
        return
    try:
        hist = json.loads(cache.metrics_history or "{}")
    except Exception:
        hist = {}
    measurements = hist.get("metrics") if isinstance(hist.get("metrics"), list) else []
    measurements.append([
        row.median_dbfs, row.dynamics_db, row.silence_share, row.energy_score, row.intro_peak_db,
    ])
    hist = {"metrics": measurements}
    cache.metrics_history = json.dumps(hist, separators=(",", ":"))
    # per-field median over all measurements (None entries skipped); with a single
    # measurement the median is that measurement itself
    for col_idx, field in enumerate(("median_dbfs", "dynamics_db", "silence_share", "energy_score", "intro_peak_db")):
        vals = [m[col_idx] for m in measurements if isinstance(m, list) and len(m) > col_idx and m[col_idx] is not None]
        setattr(cache, field, float(statistics.median(vals)) if vals else None)
    cache.fetched_at = to_iso(now)
    db.flush()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_recording(db: Session, event_id: int, track_id: str) -> TrackWaveformRecording | None:
    return db.get(TrackWaveformRecording, (event_id, track_id))


def expected_block_count(duration_ms: int | None, block_ms: int = BLOCK_MS) -> int:
    """D-534: number of block indices the raster expects - ceil(duration_ms/block_ms),
    indices 0..expected-1. duration_ms <= 0 means no expectation (never complete)."""
    if duration_ms is None or int(duration_ms) <= 0:
        return 0
    grid = int(block_ms) if block_ms and int(block_ms) > 0 else BLOCK_MS
    return -(-int(duration_ms) // grid)  # ceil


def _stored_in_raster(row: TrackWaveformRecording, blocks: dict[int, list[float]] | None = None) -> int:
    """D-534: stored block indices inside the expected raster [0, expected)."""
    grid = row.block_ms or BLOCK_MS
    expected = expected_block_count(row.duration_ms, grid)
    if expected <= 0:
        return 0
    have = _load_blocks(row) if blocks is None else blocks
    return sum(1 for i in have if 0 <= i < expected)


def coverage_of(row: TrackWaveformRecording | None, blocks: dict[int, list[float]] | None = None) -> float:
    """D-534: share of the expected raster actually stored (0..1); 1.0 = complete.
    D-560/D-563: pass the in-memory blocks to rate a not-yet-saved bestand."""
    if row is None:
        return 0.0
    grid = row.block_ms or BLOCK_MS
    expected = expected_block_count(row.duration_ms, grid)
    if expected <= 0:
        return 0.0
    return _stored_in_raster(row, blocks) / expected


def is_complete(row: TrackWaveformRecording | None) -> bool:
    """D-534: complete exactly at 100% raster coverage (duration known and every
    expected index present); blocks above the raster are irrelevant."""
    return row is not None and coverage_of(row) >= 1.0


def _load_blocks(row: TrackWaveformRecording) -> dict[int, list[float]]:
    """block_index -> [l, r]. Legacy mono floats are upmixed to [v, v]; malformed
    entries are skipped."""
    try:
        raw = json.loads(row.seconds or "{}")
    except Exception:
        return {}
    out: dict[int, list[float]] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                try:
                    out[idx] = [float(v[0]), float(v[1])]
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    continue
                out[idx] = [f, f]
    return out


def _save_blocks(row: TrackWaveformRecording, blocks: dict[int, list[float]], now: datetime) -> None:
    row.seconds = json.dumps({str(k): blocks[k] for k in sorted(blocks)}, separators=(",", ":"))
    row.updated_at = to_iso(now)


def _load_history(row: TrackWaveformRecording) -> dict:
    """D-535 (aendert D-570): measurement history {"blocks": {"<idx>": [[l, r], ...]},
    "bpm": [..], "flags": {"<idx>": [[flag, ...], ...]}} - the flag measurements run parallel
    to the block-value measurements (D-570 majority merge)."""
    try:
        raw = json.loads(row.analysis_history or "{}")
    except Exception:
        return {"blocks": {}, "bpm": [], "flags": {}}
    if not isinstance(raw, dict):
        return {"blocks": {}, "bpm": [], "flags": {}}
    blocks = raw.get("blocks") if isinstance(raw.get("blocks"), dict) else {}
    bpm = raw.get("bpm") if isinstance(raw.get("bpm"), list) else []
    flags = raw.get("flags") if isinstance(raw.get("flags"), dict) else {}
    return {
        "blocks": {str(k): v for k, v in blocks.items()},
        "bpm": [float(v) for v in bpm],
        "flags": {str(k): v for k, v in flags.items()},
    }


def _save_history(row: TrackWaveformRecording, hist: dict, now: datetime) -> None:
    row.analysis_history = json.dumps(hist, separators=(",", ":"))
    row.updated_at = to_iso(now)


def clear_history(row: TrackWaveformRecording, now: datetime) -> None:
    """D-535: drop the measurement history (row complete, rerecord reset, discard)."""
    if row.analysis_history and row.analysis_history != "{}":
        row.analysis_history = "{}"
        row.updated_at = to_iso(now)


def _merge_history_measurement(row: TrackWaveformRecording, hist: dict, kind: str, value, now: datetime):
    """D-535: append one measurement to the history and return the merged value -
    2 measurements -> mean of old+new, 3 or more -> median over all measurements."""
    if kind == "bpm":
        vals = hist["bpm"]
        vals.append(float(value))
        merged = sum(vals) / len(vals) if len(vals) == 2 else float(statistics.median(vals))
    else:
        idx = str(int(kind))
        vals = hist["blocks"].setdefault(idx, [])
        pair = [float(value[0]), float(value[1])]
        vals.append(pair)
        if len(vals) == 2:
            merged = [(vals[0][0] + vals[1][0]) / 2.0, (vals[0][1] + vals[1][1]) / 2.0]
        else:
            merged = [float(statistics.median(v[c] for v in vals)) for c in (0, 1)]
    _save_history(row, hist, now)
    return merged


def _maybe_clear_history_if_complete(row: TrackWaveformRecording, blocks: dict[int, list[float]], now: datetime) -> None:
    """D-535: the history is dropped as soon as the row reaches coverage 1.0."""
    grid = row.block_ms or BLOCK_MS
    expected = expected_block_count(row.duration_ms, grid)
    if expected > 0 and _stored_in_raster(row, blocks) >= expected:
        clear_history(row, now)


# --- D-570: per-block song-feature flags (persistence + majority merge) ---


def _load_flags(row: TrackWaveformRecording) -> dict[int, list[str]] | None:
    """D-570: parse row.feature_flags -> {block_idx: [flags]}. Returns None when the column
    is NULL - the altrow marker: the row has NO flag data (written by a daemon before this
    feature version) and behaves unchanged; a non-NULL value (incl. "{}") means flag data
    is present (possibly no flags set)."""
    if row.feature_flags is None:
        return None
    try:
        raw = json.loads(row.feature_flags)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[int, list[str]] = {}
    for k, v in raw.items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        if isinstance(v, (list, tuple)):
            out[idx] = sorted({str(f) for f in v if str(f) in FEATURE_FLAGS})
        else:
            out[idx] = []
    return out


def _save_flags(row: TrackWaveformRecording, flags: dict[int, list[str]], now: datetime) -> None:
    row.feature_flags = json.dumps({str(k): sorted(set(flags[k])) for k in sorted(flags)}, separators=(",", ":"))
    row.updated_at = to_iso(now)


def majority_flags(measurements: list[list[str]]) -> list[str]:
    """D-570: strict-majority merge of one block's flag measurements - a flag counts for
    the block when it was set in MORE than half of all measurements (per flag independent);
    a single measurement yields exactly its own flags."""
    if not measurements:
        return []
    half = len(measurements) / 2.0
    return [f for f in FEATURE_FLAGS if sum(1 for m in measurements if f in m) > half]


def _merge_flag_measurement(row: TrackWaveformRecording, hist: dict, idx: int, flags: list[str], now: datetime) -> list[str]:
    """D-570: append one flag measurement of a block to the history (D-535 pattern,
    parallel to the block values) and return the strict-majority merged flag set."""
    vals = hist["flags"].setdefault(str(int(idx)), [])
    vals.append(sorted({str(f) for f in flags if str(f) in FEATURE_FLAGS}))
    merged = majority_flags(vals)
    _save_history(row, hist, now)
    return merged


def parse_feature_flags(flags) -> list[tuple[int, list[str]]]:
    """D-570: parse the heartbeat's feature_flags list [[idx, [flag, ...]], ...] - malformed
    entries dropped, unknown flag names dropped."""
    out: list[tuple[int, list[str]]] = []
    for entry in flags or []:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        try:
            idx = int(entry[0])
        except (TypeError, ValueError):
            continue
        vals = entry[1] if isinstance(entry[1], (list, tuple)) else [entry[1]]
        fl = sorted({str(f) for f in vals if str(f) in FEATURE_FLAGS})
        out.append((idx, fl))
    return out


def merge_feature_flags(db: Session, event_id: int, track_id: str, flags: list, now: datetime | None = None) -> int:
    """D-570: merge the heartbeat's (block_index, [flags]) pairs into the recording row
    (live path, initial/partial_refetch modes) - FIRST WRITE WINS per block index, exactly
    like merge_samples: a re-delivered batch never overwrites. The first write also flips
    the altrow marker (feature_flags NULL -> "{}" / data). Returns the highest handled
    block index (-1 for an empty list). Recomputes the metrics (D-571 energy integration)."""
    now = now or _now()
    parsed = parse_feature_flags(flags)
    if not parsed:
        return -1
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=0,
            status="growing", block_ms=BLOCK_MS, created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    stored = _load_flags(row)
    if stored is None:
        stored = {}
        row.feature_flags = "{}"  # D-570: marker flips from "no flag data" to "flag data present"
    ack = -1
    changed = False
    for idx, fl in parsed:
        ack = max(ack, idx)
        if idx not in stored:  # first write wins (dedup of re-delivered batches)
            stored[idx] = fl
            changed = True
    if changed:
        _save_flags(row, stored, now)
    blocks = _load_blocks(row)
    _apply_metrics(row, blocks, now)  # D-549/D-571: full recompute incl. the flag adjustment
    db.flush()
    return ack


def _ensure_block_grid(row: TrackWaveformRecording) -> dict[int, list[float]]:
    """D-484: bring a row onto the 100 ms grid. A legacy row (block_ms = 1000, one
    mono float per second) is upsampled in place - every second value becomes 10
    blocks of [v, v] - so no stored data is lost when new 100 ms samples merge."""
    blocks = _load_blocks(row)
    grid = row.block_ms or LEGACY_BLOCK_MS
    if grid != BLOCK_MS:
        factor = max(1, grid // BLOCK_MS)
        expanded: dict[int, list[float]] = {}
        for idx, pair in blocks.items():
            for j in range(factor):
                expanded[idx * factor + j] = pair
        row.block_ms = BLOCK_MS
        return expanded
    return blocks


def _normalize_sample(sample) -> tuple[int, list[float]] | None:
    """Accept [idx, [l, r]] / [idx, v] list form and the dict form with both channels
    ({"block_index"|"index": idx, "value"|"channels": [l, r] | v)."""
    idx = value = None
    if isinstance(sample, (list, tuple)) and len(sample) >= 2:
        idx, value = sample[0], sample[1]
    elif isinstance(sample, dict):
        idx = sample.get("block_index", sample.get("index", sample.get("second_index")))
        value = sample.get("value", sample.get("channels"))
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return idx, [float(value[0]), float(value[1])]
        except (TypeError, ValueError):
            return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return idx, [f, f]


def merge_samples(db: Session, event_id: int, track_id: str, duration_ms: int, samples: list, now: datetime | None = None) -> int:
    """Merge (block_index, [l, r]) pairs into the recording; returns the waveform_ack
    (highest block_index handled, -1 for an empty list). Existing blocks are never
    overwritten (dedup + seek-back protection)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=duration_ms or 0,
            status="growing", block_ms=BLOCK_MS, created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    parsed = [p for p in (_normalize_sample(s) for s in samples or []) if p is not None]
    blocks = _ensure_block_grid(row)
    if row.status == "invalidated" and parsed:
        # D-487: the admin marked the stored wave for re-recording - the first new
        # sample delivery resets the stored values, the next recording starts at block 0
        blocks = {}
        row.block_ms = BLOCK_MS
    ack = -1
    for idx, pair in parsed:
        ack = max(ack, idx)
        if idx not in blocks:  # first write wins: no duplicate buckets, no seek-back overwrite
            blocks[idx] = pair
    if duration_ms:
        row.duration_ms = int(duration_ms)
    if blocks:
        row.status = "growing"
    _save_blocks(row, blocks, now)
    _apply_metrics(row, blocks, now)  # D-549: live full recompute from the raw blocks after every merge
    _maybe_clear_history_if_complete(row, blocks, now)  # D-535: history dropped at coverage 1.0
    db.flush()
    return ack


def finalize_recording(db: Session, event_id: int, track_id: str, duration_ms: int | None = None, now: datetime | None = None) -> str | None:
    """D-534 (aendert D-484): finalize a growing recording on track change/stop:
    "complete" only when EVERY expected raster index 0..ceil(duration_ms/block_ms)-1
    is stored (coverage == 1.0 - a recording started mid-song is NOT complete even
    when its block count would cover the duration); blocks above the raster are
    irrelevant. Otherwise "partial". Returns the final status (None when no row)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return None
    if duration_ms:
        row.duration_ms = int(duration_ms)
    blocks = _load_blocks(row)
    row.status = "complete" if is_complete(row) else "partial"
    if row.status == "complete":
        clear_history(row, now)  # D-535: history dropped once the row is complete
    _apply_metrics(row, blocks, now)  # D-549: full recompute from the raw blocks at finalize
    mirror_metrics_to_cache(db, event_id, track_id, now)  # D-549: mirror + history median (dropped at complete)
    # D-519: bpm is daemon-reported (set_analysis), not estimated here anymore
    row.updated_at = to_iso(now)
    db.flush()
    return row.status


def missing_blocks(db: Session, event_id: int, track_id: str, current_block: int | None = None, window_blocks: int | None = None) -> list[int]:
    """D-594 (aendert D-493/D-546): ALL missing raster indices of the row, ascending -
    every index in [0, expected) that is not stored yet, no capture window and no lead
    cap (the D-493 window [current_block, current_block+100] and the D-546
    MISSING_BLOCKS_LEAD_CAP are gone). Payload: 2 floats per missing block (~3600
    floats at 1800 blocks for a full 3-minute song). The legacy parameters
    current_block/window_blocks are accepted but ignored (downward compatible call
    sites). The list refreshes with every heartbeat response."""
    row = get_recording(db, event_id, track_id)
    have = set(_load_blocks(row)) if row is not None else set()
    grid = row.block_ms if row is not None and row.block_ms else BLOCK_MS
    expected = expected_block_count(row.duration_ms if row is not None else 0, grid)
    if expected <= 0:
        return []
    return [i for i in range(expected) if i not in have]


def block_indices(row: TrackWaveformRecording | None) -> set[int]:
    """D-497: the block indices currently stored on a row (empty set for no row)."""
    return set(_load_blocks(row).keys()) if row is not None else set()


def parse_samples(samples: list) -> list[tuple[int, list[float]]]:
    """D-497: public wrapper around _normalize_sample - the (block_index, [l, r])
    pairs of one heartbeat batch, malformed entries dropped."""
    return [p for p in (_normalize_sample(s) for s in samples or []) if p is not None]


def block_level(pair: list[float]) -> float:
    """D-497: mono level of one stereo block (mean of both channels), 0..1."""
    return (float(pair[0]) + float(pair[1])) / 2.0


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def is_silent_or_noise(levels: list[float]) -> bool:
    """D-497 (A3 criteria, aendert D-522): a play whose block levels are mostly below
    SILENCE_FLOOR (share >= SILENCE_SHARE) is 'mostly silent'; a play whose dynamic
    range (p90 - p10) is <= NOISE_DYN_RANGE (0.01 - essentially flat) while its mean
    level is >= NOISE_MEAN_LEVEL is flat noise. Mastered songs with a small but real
    dynamic range (p90 - p10 > 0.01) are NOT noise; a quiet sung passage (low mean but
    real dynamic range, or mean below the noise floor) is NOT classified either."""
    vals = sorted(float(v) for v in levels if v is not None)
    if not vals:
        return True  # no audio at all -> discard
    silent = sum(1 for v in vals if v < SILENCE_FLOOR)
    if silent / len(vals) >= SILENCE_SHARE:
        return True
    p90 = _percentile(vals, 0.9)
    p10 = _percentile(vals, 0.1)
    mean = sum(vals) / len(vals)
    if (p90 - p10) <= NOISE_DYN_RANGE and mean >= NOISE_MEAN_LEVEL:
        return True
    return False


def recording_mode(row: TrackWaveformRecording | None) -> str | None:
    """D-534 (aendert D-497): recording mode for the next play of a track (None = no
    record request). Disjunctive decision tree, always decided from the ACTUAL block
    bestand (coverage helper), never from a possibly stale status field - a row damaged
    by discard_blocks falls back automatically. Branches (first hit wins):
    no row / invalidated -> initial; revalidation_pending -> full_revalidation;
    coverage == 1.0 -> None (D-472 stays: complete is never re-recorded); missing
    blocks with plays 0 -> initial, 1 -> full_revalidation, 2 -> partial_refetch;
    missing blocks with plays >= 3 and coverage >= the D-562 gate -> gap refetch
    (partial_refetch transport with missing_blocks, no full re-record); missing blocks
    with plays >= 3 and coverage below the gate -> full_revalidation (never frozen
    below the gate). D-561: with revalidation_pending == 0 (D-560 clear) an incomplete
    raster is served by partial_refetch on EVERY further play until coverage == 1.0."""
    if row is None or row.status == "invalidated":
        return "initial"
    if row.revalidation_pending:
        return "full_revalidation"
    if is_complete(row):
        return None  # D-472/D-534: full raster coverage is never re-recorded
    plays = row.recording_plays or 0
    if plays <= 0:
        return "initial"
    if plays == 1:
        return "full_revalidation"
    if plays == 2:
        return "partial_refetch"
    if coverage_of(row) >= min_coverage_gate(row.duration_ms):
        return "partial_refetch"  # D-534/D-562: gap refetch over the partial_refetch transport
    return "full_revalidation"  # D-534: below the gate a thrice-played song stays fully record-needed


def needs_recording(db: Session, event_id: int, track_id: str) -> bool:
    """D-534: the backend asks the daemon to (continue) recording whenever the mode
    tree returns a mode - every state with missing blocks yields True (gap refetch
    included), only full coverage (or no missing blocks) yields False."""
    return recording_mode(get_recording(db, event_id, track_id)) is not None


def bump_recording_plays(db: Session, event_id: int, track_id: str, now: datetime | None = None) -> int:
    """D-497: one finished recording play counted; returns the new counter value."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return 0
    row.recording_plays = (row.recording_plays or 0) + 1
    row.updated_at = to_iso(now)
    db.flush()
    return row.recording_plays


def _tonality_changed(key, mode_v, base_key, base_mode) -> bool:
    """D-560 (R1): shared tonality-change predicate, extracted from apply_final_analysis
    (D-535/D-547) and reused by the R1 clear condition - a reported key or mode that
    differs from the pre-play baseline snapshot means the tonality changed."""
    try:
        return (
            (key is not None and base_key is not None and int(key) != int(base_key))
            or (mode_v is not None and base_mode is not None and int(mode_v) != int(base_mode))
        )
    except (TypeError, ValueError):
        return False


def _noise_affected_indices(blocks: dict[int, list[float]], parsed: list) -> set[int]:
    """D-563 (R4): the stored block indices whose newly delivered raw level differs from
    the stored value by more than FULL_REVALIDATION_NOISE_ABS_DIFF - evaluated on the
    raw test material of the play BEFORE any mean/median merge."""
    affected = set()
    for idx, pair in parsed:
        if idx in blocks and abs(block_level(pair) - block_level(blocks[idx])) > FULL_REVALIDATION_NOISE_ABS_DIFF:
            affected.add(idx)
    return affected


def _has_noise_trigger(affected: set[int]) -> bool:
    """D-563 (R4): True when the affected indices contain a run of at least
    NOISE_TRIGGER_CONSECUTIVE_BLOCKS directly consecutive indices."""
    run = 0
    prev = None
    for i in sorted(affected):
        run = run + 1 if prev is not None and i == prev + 1 else 1
        if run >= NOISE_TRIGGER_CONSECUTIVE_BLOCKS:
            return True
        prev = i
    return False


def apply_revalidation(db: Session, event_id: int, track_id: str, samples: list, now: datetime | None = None,
                       final_analysis: dict | None = None, baseline: dict | None = None,
                       feature_flags: list | None = None) -> bool:
    """D-497/D-535/D-548 (aendert D-560/D-563) full_revalidation play end. Every delivered
    value of an already stored block is MERGED via the per-block measurement history
    (D-548: 2nd measurement -> mean of stored+new, 3rd and later -> median over all
    measurements, seeded with the stored value); blocks not yet stored are written
    directly. revalidation_pending is assigned unconditionally by the D-560 decision
    tree (first hit wins), which runs after apply_final_analysis in the same heartbeat:
    1. D-563 noise gate triggers -> processing exclusively per D-563: while
       noise_pending_count < NOISE_PENDING_CAP the affected blocks are discarded
       (stored values + history entries) and NOT merged; pending = 1 exactly when the
       coverage thereby falls below the D-562 gate (then noise_pending_count += 1),
       else pending = 0 and the gaps are refetched via partial_refetch. At/above the cap
       the gate never sets pending again and all values merge regularly.
    2. otherwise the clear condition holds (unchanged tonality vs the baseline via the
       shared predicate, final vs baseline BPM both present and within
       REVALIDATION_BPM_CLEAR_MAX_DIFF or identical, coverage >= min_coverage_gate) ->
       revalidation_pending = 0. A failed BPM condition never sets pending itself.
    3. otherwise the unchanged raster rule: pending = 1 exactly when raster indices are
       still missing after the play.
    D-570: feature_flags (the play's deduped (idx, [flags]) pairs) are merged with the same
    per-block measurement history (parallel to the block values, hist["flags"]): a stored
    block's new measurement is appended and the stored flag set takes the strict-majority
    merged result; a previously missing block takes the measurement directly (one
    measurement -> its own flags).
    Returns the pending flag and persists it."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return False
    blocks = _ensure_block_grid(row)
    hist = _load_history(row)
    parsed = parse_samples(samples)
    parsed_flags = parse_feature_flags(feature_flags)
    # D-563 (R4): noise gate on the raw test material BEFORE any mean/median merge
    affected = _noise_affected_indices(blocks, parsed)
    noise_hit = _has_noise_trigger(affected)
    noise_count = row.noise_pending_count or 0
    pending = False
    if noise_hit and noise_count < NOISE_PENDING_CAP:
        # discard the affected blocks (stored values + history entries), merge the rest
        discard_blocks(db, event_id, track_id, sorted(affected), now)
        blocks = _load_blocks(row)
        hist = _load_history(row)
        flags_now = _load_flags(row) or {}
        for idx, pair in parsed:
            if idx in affected:
                continue  # D-563: affected blocks are not merged into the history
            if idx in blocks:
                if str(idx) not in hist["blocks"]:
                    hist["blocks"][str(idx)] = [list(blocks[idx])]
                blocks[idx] = _merge_history_measurement(row, hist, str(idx), pair, now)
            else:
                blocks[idx] = pair
        for idx, fl in parsed_flags:
            if idx in affected:
                continue  # D-563/D-570: discarded blocks take no flag measurement either
            if idx in blocks:
                if str(idx) not in hist["flags"]:
                    hist["flags"][str(idx)] = [list(flags_now.get(idx, []))]  # seed with the stored flags
                flags_now[idx] = _merge_flag_measurement(row, hist, idx, fl, now)
            else:
                flags_now[idx] = fl
        if flags_now or row.feature_flags is not None:
            _save_flags(row, flags_now, now)
        # D-563: pending exclusively from the D-562 gate after the discard
        pending = coverage_of(row, blocks) < min_coverage_gate(row.duration_ms)
        if pending:
            row.noise_pending_count = noise_count + 1
    else:
        flags_now = _load_flags(row) or {}
        for idx, pair in parsed:
            if idx in blocks:
                if str(idx) not in hist["blocks"]:
                    hist["blocks"][str(idx)] = [list(blocks[idx])]  # seed with the stored value
                blocks[idx] = _merge_history_measurement(row, hist, str(idx), pair, now)
            else:
                blocks[idx] = pair  # first measurement of a previously missing block
        for idx, fl in parsed_flags:
            if idx in blocks:
                if str(idx) not in hist["flags"]:
                    hist["flags"][str(idx)] = [list(flags_now.get(idx, []))]  # seed with the stored flags
                flags_now[idx] = _merge_flag_measurement(row, hist, idx, fl, now)
            else:
                flags_now[idx] = fl  # first measurement of a previously missing block
        if flags_now or row.feature_flags is not None:
            _save_flags(row, flags_now, now)
        # D-560 (R1): clear condition -> pending = 0; otherwise the raster rule
        clear = False
        if final_analysis is not None and baseline is not None:
            fa_bpm = final_analysis.get("bpm")
            base_bpm = baseline.get("bpm")
            try:
                bpm_ok = (
                    base_bpm is not None
                    and fa_bpm is not None
                    and (
                        abs(float(fa_bpm) - float(base_bpm)) < REVALIDATION_BPM_CLEAR_MAX_DIFF
                        or float(fa_bpm) == float(base_bpm)
                    )
                )
            except (TypeError, ValueError):
                bpm_ok = False
            if (
                not _tonality_changed(
                    final_analysis.get("track_key"), final_analysis.get("track_mode"),
                    baseline.get("track_key"), baseline.get("track_mode"),
                )
                and bpm_ok
                and coverage_of(row, blocks) >= min_coverage_gate(row.duration_ms)
            ):
                clear = True
        if not clear:
            grid = row.block_ms or BLOCK_MS
            expected = expected_block_count(row.duration_ms, grid)
            if expected and _stored_in_raster(row, blocks) < expected:
                pending = True  # raster indices still missing after the play
    row.revalidation_pending = 1 if pending else 0
    _save_blocks(row, blocks, now)
    _apply_metrics(row, blocks, now)  # D-549: full recompute from the raw blocks after a full_revalidation
    mirror_metrics_to_cache(db, event_id, track_id, now)  # D-549: one history measurement per revalidation run
    _maybe_clear_history_if_complete(row, blocks, now)  # D-535: history dropped at coverage 1.0
    db.flush()
    return pending


def discard_blocks(db: Session, event_id: int, track_id: str, indices, now: datetime | None = None) -> int:
    """D-497: drop the given block indices from the stored row (a silent/noise play
    delivered them, they are discarded - previously stored values stay). Returns
    the number of blocks actually removed."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        return 0
    blocks = _load_blocks(row)
    drop = set()
    for i in indices or []:
        try:
            drop.add(int(i))
        except (TypeError, ValueError):
            continue
    n = 0
    for i in drop:
        if i in blocks:
            del blocks[i]
            n += 1
    if n:
        _save_blocks(row, blocks, now)
        # D-535: the measurement history of discarded indices is dropped as well
        hist = _load_history(row)
        dropped = [str(i) for i in drop if str(i) in hist["blocks"]]
        if dropped:
            for k in dropped:
                del hist["blocks"][k]
            _save_history(row, hist, now)
        # D-563/D-570: the flag history AND the stored flags of discarded indices go too
        hist = _load_history(row)
        dropped_flags = [str(i) for i in drop if str(i) in hist["flags"]]
        stored_flags = _load_flags(row)
        if stored_flags is not None:
            removed = [i for i in drop if i in stored_flags]
            if removed or dropped_flags:
                for i in removed:
                    del stored_flags[i]
                _save_flags(row, stored_flags, now)
        if dropped_flags:
            for k in dropped_flags:
                del hist["flags"][k]
            _save_history(row, hist, now)
        db.flush()
    return n


def recording_values(row: TrackWaveformRecording) -> list[list[float] | None]:
    """D-484: values on the normalized 100 ms stereo grid, ordered by block position
    (entry i = 100 ms slot i, [l, r]). D-481: the list is padded with None up to the
    highest recorded block, so a recording that started mid-song keeps its offset
    after a reload - the leading nulls render as gaps, they never slide the wave to
    the card start. Legacy rows (block_ms = 1000) are upsampled 10x and upmixed."""
    blocks = _load_blocks(row)
    if not blocks:
        return []
    grid = row.block_ms or LEGACY_BLOCK_MS
    factor = max(1, grid // BLOCK_MS)
    top = max(blocks)
    out: list[list[float] | None] = [None] * ((top + 1) * factor)
    for idx, pair in blocks.items():
        for j in range(factor):
            out[idx * factor + j] = pair
    return out


def live_waveform(db: Session, event_id: int, track_id: str) -> dict:
    """Stateless live read for /api/public/status: collected blocks plus the
    100 ms-normalized stereo values of the current (possibly still growing)
    recording. D-570: "flags" carries the per-block feature flags ({str(idx): [flags]}),
    None when the row has no flag data (altrow marker)."""
    row = get_recording(db, event_id, track_id)
    if row is None:
        return {"status": None, "blocks_collected": 0, "values": {}, "bpm": None, "energy": None, "flags": None}
    values = recording_values(row)
    flags = _load_flags(row)
    return {
        "status": row.status,
        "blocks_collected": len(values),
        "values": {str(i): v for i, v in enumerate(values) if v is not None},
        # D-499/D-519: live BPM - the daemon-reported value of the recording (None until estimable)
        "bpm": row.bpm,
        "energy": row.energy_score,  # D-549: live energy score of the recording (None without data)
        "flags": {str(k): v for k, v in flags.items()} if flags is not None else None,  # D-570
    }


def recordings_bpm(db: Session, event_id: int, track_ids: list[str]) -> dict[str, float | None]:
    """D-499/D-519: BPM per finished (complete|partial|invalidated) recording of the
    active event - the daemon-reported value stored on the row (None until estimable)."""
    out: dict[str, float | None] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status.in_(["complete", "partial", "invalidated"]),
        )
    ).scalars().all()
    for row in rows:
        out[row.spotify_track_id] = row.bpm
    return out


def recordings_energies(db: Session, event_id: int, track_ids: list[str]) -> dict[str, int | None]:
    """D-549: energy score per finished (complete|partial|invalidated) recording of the
    active event - the value recomputed from the raw blocks (None without data)."""
    out: dict[str, int | None] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status.in_(["complete", "partial", "invalidated"]),
        )
    ).scalars().all()
    for row in rows:
        out[row.spotify_track_id] = row.energy_score
    return out


def set_analysis(db: Session, event_id: int, track_id: str, key=None, mode=None, bpm=None, now: datetime | None = None) -> None:
    """D-519: store the daemon-reported evaluated values (track_key 0..11, track_mode
    0/1, bpm) on the recording row - the latest reported value wins. Creates the row
    when it does not exist yet (same upsert pattern as merge_samples)."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None:
        row = TrackWaveformRecording(
            event_id=event_id, spotify_track_id=track_id, seconds="{}", duration_ms=0,
            status="growing", block_ms=BLOCK_MS, created_at=to_iso(now), updated_at=to_iso(now),
        )
        db.add(row)
    if key is not None:
        try:
            k = int(key)
            if 0 <= k <= 11:
                row.track_key = k  # out-of-range values are ignored, the last valid one stays
        except (TypeError, ValueError):
            pass
    if mode is not None:
        try:
            m = int(mode)
            if m in (0, 1):
                row.track_mode = m
        except (TypeError, ValueError):
            pass
    if bpm is not None:
        try:
            row.bpm = float(bpm)
        except (TypeError, ValueError):
            pass
    row.updated_at = to_iso(now)
    db.flush()


def apply_final_analysis(db: Session, event_id: int, track_id: str, analysis: dict, mode: str | None, baseline: dict | None = None, now: datetime | None = None) -> str:
    """D-535/D-547: end-of-play daemon analysis (D-524 final_analysis) per recording
    mode. initial: stored as-is (D-524 unchanged, latest wins). partial_refetch (and
    gap refetch over the same transport): ignored entirely - neither stored nor
    published, the stored values stay. full_revalidation: the new values are compared
    against the PRE-PLAY baseline snapshot (taken at session opening, because live
    values overwrite the row during the play) - only a different TONALITY marks
    revalidation_pending and the new values are NOT stored; the BPM is no longer
    thresholded (D-547, aendert D-535): every final BPM enters the measurement history
    (seeded with the baseline) and the row takes the merged value (2 measurements ->
    mean, 3+ -> median). Returns "stored" | "merged" | "pending" | "ignored"."""
    now = now or _now()
    key = analysis.get("track_key")
    mode_v = analysis.get("track_mode")
    bpm = analysis.get("bpm")
    if mode == "partial_refetch":
        return "ignored"  # D-535: partial_refetch plays never change key/BPM
    row = get_recording(db, event_id, track_id)
    if mode == "full_revalidation" and baseline is not None:
        if row is None:
            return "ignored"
        base_key = baseline.get("track_key")
        base_mode = baseline.get("track_mode")
        base_bpm = baseline.get("bpm")
        tonality_changed = _tonality_changed(key, mode_v, base_key, base_mode)  # D-560: shared predicate
        if tonality_changed:
            row.revalidation_pending = 1  # D-547: only a tonality change sets pending now
            row.updated_at = to_iso(now)
            db.flush()
            return "pending"
        hist = _load_history(row)
        if bpm is not None:
            try:
                if not hist["bpm"] and base_bpm is not None:
                    hist["bpm"] = [float(base_bpm)]  # seed with the pre-play baseline value
                row.bpm = _merge_history_measurement(row, hist, "bpm", float(bpm), now)
            except (TypeError, ValueError):
                pass
        if key is not None:
            try:
                k = int(key)
                if 0 <= k <= 11:
                    row.track_key = k
            except (TypeError, ValueError):
                pass
        if mode_v is not None:
            try:
                m = int(mode_v)
                if m in (0, 1):
                    row.track_mode = m
            except (TypeError, ValueError):
                pass
        row.updated_at = to_iso(now)
        db.flush()
        return "merged"
    # initial (or unknown mode): D-524 unchanged - the latest reported value wins
    set_analysis(db, event_id, track_id, key, mode_v, bpm, now)
    return "stored"


def recording_key(db: Session, event_id: int, track_id: str) -> dict | None:
    """D-519: the daemon-reported {key, mode} of one recording row (None until estimable)."""
    row = get_recording(db, event_id, track_id)
    if row is None or row.track_key is None or row.track_mode not in (0, 1):
        return None
    return {"key": int(row.track_key), "mode": int(row.track_mode)}


def recordings_keys(db: Session, event_id: int, track_ids: list[str]) -> dict[str, dict | None]:
    """D-519: {key, mode} per daemon recording of the active event (daemon mode keys
    map of /api/public/waveforms - values reported by the daemon, None until estimable)."""
    out: dict[str, dict | None] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
        )
    ).scalars().all()
    for row in rows:
        if row.track_key is not None and row.track_mode in (0, 1):
            out[row.spotify_track_id] = {"key": int(row.track_key), "mode": int(row.track_mode)}
        else:
            out[row.spotify_track_id] = None
    return out


def recordings_complete(db: Session, event_id: int, track_ids: list[str]) -> dict[str, bool]:
    """D-536: map track_id -> complete flag (coverage == 1.0 on the recording row,
    D-534) for every requested track; no row -> False. Served by the waveforms endpoint
    and the admin playlist (daemon mode only)."""
    out: dict[str, bool] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
        )
    ).scalars().all()
    have = {row.spotify_track_id: is_complete(row) for row in rows}
    for tid in track_ids:
        out[tid] = have.get(tid, False)
    return out


def recordings_flags(db: Session, event_id: int, track_ids: list[str]) -> dict[str, dict[str, list[str]] | None]:
    """D-570: {str(block_idx): [flags]} per finished (complete|partial|invalidated) recording
    of the active event; None per track when the row has NO flag data (altrow marker NULL -
    the row behaves unchanged and is never feature-adjusted). Served by the waveforms endpoint."""
    out: dict[str, dict[str, list[str]] | None] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status.in_(["complete", "partial", "invalidated"]),
        )
    ).scalars().all()
    for row in rows:
        flags = _load_flags(row)
        out[row.spotify_track_id] = {str(k): v for k, v in flags.items()} if flags is not None else None
    return out


def recordings_map(db: Session, event_id: int, track_ids: list[str]) -> dict[str, list[list[float] | None]]:
    """Complete read path for mode "daemon": 100 ms-normalized stereo values
    (None-padded up to the highest recorded block, D-481) for every track with a
    finished (complete|partial) recording of the active event. D-487: rows marked
    "invalidated" are served too - the old wave stays visible until the song plays
    again and the live override replaces it."""
    out: dict[str, list[list[float] | None]] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status.in_(["complete", "partial", "invalidated"]),
        )
    ).scalars().all()
    for row in rows:
        out[row.spotify_track_id] = recording_values(row)
    return out


def reset_recording_for_rerecord(db: Session, event_id: int, track_id: str, now: datetime | None = None) -> bool:
    """D-522 (aendert D-487, D-531): a new recording of an invalidated song has STARTED -
    drop the old stored wave immediately (not only on the first delivered sample), so
    the old values stop being served by recordings_map/live_waveform from the next status
    read on. The reset also clears recording_plays, revalidation_pending and
    noise_pending_count (D-563), so
    recording_mode is "initial" again right after the reset - a frozen row (plays >= 3)
    would otherwise stay frozen and the record request would never go out. The
    daemon-reported analysis values track_key/track_mode/bpm belong to the OLD wave and
    are cleared as well; the new estimate arrives via the daemon heartbeats
    (set_analysis, D-519/D-524). Returns True when a row was reset."""
    now = now or _now()
    row = get_recording(db, event_id, track_id)
    if row is None or row.status != "invalidated":
        return False
    row.seconds = "{}"
    row.block_ms = BLOCK_MS
    row.status = "growing"
    row.recording_plays = 0
    row.revalidation_pending = 0
    row.noise_pending_count = 0  # D-563: the noise-gate discard counter belongs to the OLD wave
    row.track_key = None
    row.track_mode = None
    row.bpm = None
    # D-570: the feature flags belong to the OLD wave as well - cleared back to the
    # "no flag data" marker (NULL); the new recording's flags flip it again on first write
    row.feature_flags = None
    # D-549: the metrics belong to the OLD wave as well - cleared with it
    row.median_dbfs = None
    row.dynamics_db = None
    row.silence_share = None
    row.energy_score = None
    row.intro_peak_db = None
    clear_history(row, now)  # D-535: the history of the OLD wave is dropped too
    row.updated_at = to_iso(now)
    db.flush()
    return True


def diagnose_recordings(db: Session, event_id: int) -> list[dict]:
    """D-527: read-only diagnostic of every recording row of the event - status,
    recording_plays, stored vs expected block count and the missing block intervals
    (inclusive [start, end]) over the expected 100 ms grid of the row's duration."""
    rows = db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event_id)).scalars().all()
    out: list[dict] = []
    for row in rows:
        blocks = _load_blocks(row)
        grid = row.block_ms or BLOCK_MS
        expected = -(-row.duration_ms // grid) if row.duration_ms > 0 else 0  # ceil
        have = set(blocks)
        intervals: list[list[int]] = []
        i = 0
        while i < expected:
            if i not in have:
                j = i
                while j < expected and j not in have:
                    j += 1
                intervals.append([i, j - 1])
                i = j
            else:
                i += 1
        out.append({
            "spotify_track_id": row.spotify_track_id,
            "status": row.status,
            "recording_plays": row.recording_plays or 0,
            "duration_ms": row.duration_ms,
            "blocks_stored": len(blocks),
            "blocks_expected": expected,
            "missing_intervals": intervals,
        })
    return out


def invalidate_all(db: Session, event_id: int, now: datetime | None = None) -> int:
    """D-495: mark every recording row of the event as "invalidated" (re-record on the
    next play); returns the number of rows flipped. Values stay stored and served."""
    now = now or _now()
    rows = db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event_id)).scalars().all()
    n = 0
    for row in rows:
        if row.status != "invalidated":
            row.status = "invalidated"
            row.updated_at = to_iso(now)
            n += 1
    db.flush()
    return n


def delete_event_recordings(db: Session, event_id: int) -> int:
    """Cleanup hook: drop the event-scoped recording rows when an event ends."""
    rows = db.execute(select(TrackWaveformRecording).where(TrackWaveformRecording.event_id == event_id)).scalars().all()
    n = len(rows)
    for row in rows:
        db.delete(row)
    db.flush()
    if n:
        logger.info("deleted %d waveform recording rows of archived event %s", n, event_id)
    return n
