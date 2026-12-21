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

from ...models import TrackWaveformRecording
from ...timeutil import to_iso

from .blocks import *  # sibling (split module)
from .blocks import _stored_in_raster  # sibling private name (split module)
from .blocks import _load_blocks  # sibling private name (split module)
from .blocks import _save_blocks  # sibling private name (split module)
from .blocks import _load_history  # sibling private name (split module)
from .blocks import _save_history  # sibling private name (split module)
from .blocks import _merge_history_measurement  # sibling private name (split module)
from .blocks import _maybe_clear_history_if_complete  # sibling private name (split module)
from .blocks import _ensure_block_grid  # sibling private name (split module)
from .blocks import _normalize_sample  # sibling private name (split module)
from .blocks import _percentile  # sibling private name (split module)
from .blocks import _now  # cross-ref (split fix)
from .flags import _load_flags, _save_flags  # flag storage (acyclic: flags -> blocks)
from .flags import FEATURE_FLAGS  # cross-ref (split fix)

TEKK_MIN_BPM = 145.0  # D-564: BPM at/above which the pulse gate applies


TEKK_MIN_PULSE = 0.6  # D-564: min normalized autocorrelation strength at the beat lag;


PULSE_MIN_BLOCKS = 20  # D-564: min stored blocks for a pulse estimate (2 s of audio);


ENERGY_LOUD_WEIGHT = 70.0  # D-549/D-564: weight of the loudness term


ENERGY_DYN_WEIGHT = 30.0  # D-549/D-564: weight of the dynamics/pulse term


ENERGY_SIL_WEIGHT = 20.0  # D-549/D-564: weight subtracted for the silence share


DYNAMICS_DIVISOR_DB = 15.0  # D-564 (aendert D-549's 40): 10-13 dB block dynamics -> 0.67-0.87


LOUD_FULL_SCALE_DBFS = 60.0  # D-549: loud = clamp((median_dbfs + 60)/60, 0, 1)


ENERGY_FEATURE_MAX_ADJUST = 10.0  # D-571: max |adjust| of the energy score (points)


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
    from ...models import TrackCache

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
        from .revalidation import _tonality_changed  # lazy (avoids import cycle)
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


def recordings_invalidated(db: Session, event_id: int, track_ids: list[str]) -> dict[str, bool]:
    """D-623: map track_id -> True when the track has a recording row with status
    "invalidated" (re-record pending); no row or other status -> False."""
    out: dict[str, bool] = {}
    if not track_ids:
        return out
    rows = db.execute(
        select(TrackWaveformRecording.spotify_track_id).where(
            TrackWaveformRecording.event_id == event_id,
            TrackWaveformRecording.spotify_track_id.in_(track_ids),
            TrackWaveformRecording.status == "invalidated",
        )
    ).scalars().all()
    invalidated = set(rows)
    for tid in track_ids:
        out[tid] = tid in invalidated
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

