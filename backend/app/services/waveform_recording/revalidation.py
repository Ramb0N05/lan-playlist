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
from .flags import *  # sibling (split module)
from .metrics import *  # sibling (split module)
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
from .flags import _load_flags  # sibling private name (split module)
from .flags import _save_flags  # sibling private name (split module)
from .flags import _merge_flag_measurement  # sibling private name (split module)
from .metrics import _apply_metrics  # sibling private name (split module)
from .blocks import _now  # cross-ref (split fix)

logger = logging.getLogger(__name__)

NOISE_DYN_RANGE = 0.01  # p90 - p10 of block levels at/below which a play is flat


NOISE_MEAN_LEVEL = 0.03  # ...and the mean level at/above which flat = noise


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




REVALIDATION_BPM_CLEAR_MAX_DIFF = 3.0  # D-560: max |final_bpm - baseline_bpm| for a clear


FULL_REVALIDATION_NOISE_ABS_DIFF = 0.25  # D-563: absolute block-level diff that marks a block


NOISE_TRIGGER_CONSECUTIVE_BLOCKS = 3  # D-563: run length of affected indices that triggers


NOISE_PENDING_CAP = 2  # D-563: after this many discards the gate never sets pending again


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

