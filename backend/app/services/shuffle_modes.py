"""D-551..D-557: shuffle modes beyond plain random (MOD-399/D-089 infrastructure).

All modes reuse the two-phase transfer of services/playlist.py (DB positions first,
then _transfer_shuffled_order with the shuffle marker) and the injectable rng, so they
are deterministic in tests. Per-song features come from the DB only:
- tonality (key/mode): recording row in daemon mode, TrackCache in api mode (D-515/D-519)
- BPM: the daemon-reported recording value (daemon mode)
- energy_score / median_dbfs: recording row first, TrackCache mirror as fallback (D-549)

Cold-start rule (binding for every mode): songs without data (never played - no PlayHistory
row and no SongPlayCounter plays/partials) are treated as neutral and marked in the result
("coldstart" list); once the first play delivered BPM/key/energy, the next run uses the
real values. No automatic re-shuffle.
"""

from __future__ import annotations

import random
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Song, SongPlayCounter, TrackCache, TrackWaveformRecording
from .playlist import song_played
from .waveform_recording import get_recording

SHUFFLE_MODES = ("random", "camelot", "bpm_arc", "energy", "level_gate", "moshpit", "grumpy")

# Camelot wheel numbers per key (C..B), major/minor (same tables as frontend tonality.ts,
# D-528 standard wheel); relative Dur/Moll pairs share the number
CAMELOT_MAJOR = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1]
CAMELOT_MINOR = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10]

# D-552: bpm_arc window size - runs of ascending windows, every 4th window is a valley (reset)
BPM_ARC_WINDOW = 3
# D-554: level_gate swap threshold in dB between the median_dbfs of two neighbours
LEVEL_GATE_THRESHOLD_DB = 6.0
LEVEL_GATE_MAX_PASSES = 50
# D-553: energy 2-opt iteration/improvement cap (deterministic for a given rng base order)
ENERGY_2OPT_MAX_ITER = 2000


def camelot_number(key: int, mode: int) -> int | None:
    """Camelot wheel number 1..12 for a Spotify key/mode pair (None when unknown)."""
    if key is None or mode not in (0, 1):
        return None
    if not (0 <= int(key) <= 11):
        return None
    return CAMELOT_MAJOR[int(key)] if mode == 1 else CAMELOT_MINOR[int(key)]


def camelot_distance(a: int, b: int) -> int:
    """Circular distance of two Camelot numbers on the 12-wheel (0..6)."""
    d = abs(int(a) - int(b)) % 12
    return min(d, 12 - d)


def camelot_compatible(a: int | None, b: int | None) -> bool:
    """D-551: harmonic compatibility - same or +/-1 Camelot number (relative Dur/Moll
    pairs share the number). Missing keys are neutral (compatible with everything)."""
    if a is None or b is None:
        return True
    return camelot_distance(a, b) <= 1


def norm_bpm(bpm: float) -> float:
    """D-552: octave-normalize a BPM into [75, 150) - half/double time counts as the
    octave equivalent (75 ~ 150)."""
    b = float(bpm)
    while b < 75.0:
        b *= 2.0
    while b >= 150.0:
        b /= 2.0
    return b


def bpm_octave_jump(a: float | None, b: float | None) -> float:
    """D-556: octave-aware BPM jump between two neighbours - the difference of the
    octave-normalized BPMs (75 ~ 150 -> jump 0). Missing BPM -> neutral 0."""
    if a is None or b is None:
        return 0.0
    return abs(norm_bpm(a) - norm_bpm(b))


def song_features(db: Session, event_id: int, songs: Sequence[Song]) -> dict[str, dict]:
    """Per-track feature dict: {key, mode, bpm, energy, median_dbfs, coldstart}."""
    from ..config import get_settings

    source = get_settings().waveform_source
    track_ids = [s.spotify_track_id for s in songs]
    recordings = {
        r.spotify_track_id: r
        for r in db.execute(
            select(TrackWaveformRecording).where(
                TrackWaveformRecording.event_id == event_id,
                TrackWaveformRecording.spotify_track_id.in_(track_ids),
            )
        ).scalars().all()
    }
    caches = {c.spotify_track_id: c for c in db.execute(select(TrackCache)).scalars().all()}
    counters = {
        c.spotify_track_id: c
        for c in db.execute(
            select(SongPlayCounter).where(
                SongPlayCounter.event_id == event_id, SongPlayCounter.spotify_track_id.in_(track_ids)
            )
        ).scalars().all()
    }
    out: dict[str, dict] = {}
    for s in songs:
        tid = s.spotify_track_id
        rec = recordings.get(tid)
        cache = caches.get(tid)
        if source == "daemon":
            key = rec.track_key if rec is not None else None
            mode = rec.track_mode if rec is not None else None
            bpm = rec.bpm if rec is not None else None
        else:  # api mode: tonality from Spotify audio-features cache (D-515/D-518)
            key = cache.track_key if cache is not None and cache.track_key is not None and cache.track_key >= 0 else None
            mode = cache.track_mode if cache is not None else None
            bpm = None  # api mode carries no BPM
        energy = (rec.energy_score if rec is not None else None) or (cache.energy_score if cache is not None else None)
        median_dbfs = (rec.median_dbfs if rec is not None else None)
        if median_dbfs is None and cache is not None:
            median_dbfs = cache.median_dbfs
        counter = counters.get(tid)
        played = song_played(db, s) or bool(counter and ((counter.plays or 0) > 0 or (counter.partial_plays or 0) > 0))
        out[tid] = {
            "key": key,
            "mode": mode,
            "bpm": bpm,
            "energy": energy,
            "median_dbfs": median_dbfs,
            "coldstart": not played,  # never played -> no data yet -> neutral in every mode
        }
    return out


def _camelot_of(feat: dict) -> int | None:
    return camelot_number(feat["key"], feat["mode"])


# --- the modes; each takes (songs, features, rng) and returns the ordered song list ---


def mode_random(songs: list, feats: dict, rng) -> list:
    order = list(songs)
    rng.shuffle(order)
    return order


def mode_camelot(songs: list, feats: dict, rng) -> list:
    """D-551: random base, greedy with a lookahead of 2..3 random candidates - the
    successor must be harmonically compatible (same or +/-1 Camelot number; missing keys
    are neutral). When no candidate is compatible, the rest follows in random order."""
    remaining = list(songs)
    rng.shuffle(remaining)
    out: list = []
    current_num = None
    while remaining:
        k = min(rng.randint(2, 3), len(remaining))
        candidates = rng.sample(remaining, k)
        chosen = None
        for cand in candidates:
            num = _camelot_of(feats[cand.spotify_track_id])
            if camelot_compatible(current_num, num):
                chosen = cand
                break
        if chosen is None:
            chosen = candidates[0]  # no compatible candidate -> random order continues
        remaining.remove(chosen)
        out.append(chosen)
        current_num = _camelot_of(feats[chosen.spotify_track_id])
    return out


def mode_bpm_arc(songs: list, feats: dict, rng) -> list:
    """D-552: DJ-set arc out of BPM windows - runs of BPM_ARC_WINDOW ascending songs,
    then a valley (reset, descending), window sorting only (the window boundaries come
    from the shuffled base order). Half/double-time counts as octave equivalent (75 ~ 150)
    via norm_bpm. Songs without BPM stay neutral (sorted last within their window)."""
    base = list(songs)
    rng.shuffle(base)
    out: list = []
    for w, start in enumerate(range(0, len(base), BPM_ARC_WINDOW)):
        window = base[start:start + BPM_ARC_WINDOW]
        valley = ((w + 1) % 4) == 0  # every 4th window is the tal/reset

        def sort_key(s):
            bpm = feats[s.spotify_track_id]["bpm"]
            if bpm is None:
                return (1, 0.0)  # missing BPM: neutral, last in both directions
            return (0, -norm_bpm(bpm) if valley else norm_bpm(bpm))

        window.sort(key=sort_key)
        out.extend(window)
    return out


def _energy_objective(order: list, feats: dict) -> float:
    """Sum of |energy[i+1] - energy[i]| over neighbours; missing energy -> neutral 0."""
    total = 0.0
    for a, b in zip(order, order[1:]):
        ea = feats[a.spotify_track_id]["energy"]
        eb = feats[b.spotify_track_id]["energy"]
        if ea is None or eb is None:
            continue
        total += abs(float(ea) - float(eb))
    return total


def mode_energy(songs: list, feats: dict, rng) -> list:
    """D-553: minimize the sum of the energy-score differences between neighbours with a
    2-opt local search over the rng-shuffled base order, capped at ENERGY_2OPT_MAX_ITER
    improving iterations (deterministic for a given rng)."""
    order = list(songs)
    rng.shuffle(order)
    best = _energy_objective(order, feats)
    n = len(order)
    iterations = 0
    improved = True
    while improved and iterations < ENERGY_2OPT_MAX_ITER:
        improved = False
        for i in range(n - 1):
            for j in range(i + 1, n):
                order[i:j + 1] = reversed(order[i:j + 1])
                cand = _energy_objective(order, feats)
                iterations += 1
                if cand < best - 1e-9:
                    best = cand
                    improved = True
                else:
                    order[i:j + 1] = reversed(order[i:j + 1])  # revert
                if iterations >= ENERGY_2OPT_MAX_ITER:
                    break
            if iterations >= ENERGY_2OPT_MAX_ITER:
                break
    return order


def mode_level_gate(songs: list, feats: dict, rng) -> list:
    """D-554: random base, then correction passes - every neighbour pair whose
    median_dbfs differs by more than LEVEL_GATE_THRESHOLD_DB is swapped; repeated until no
    violation remains or LEVEL_GATE_MAX_PASSES is reached. Missing median -> no violation."""
    order = list(songs)
    rng.shuffle(order)
    for _ in range(LEVEL_GATE_MAX_PASSES):
        swapped = False
        for i in range(len(order) - 1):
            a = feats[order[i].spotify_track_id]["median_dbfs"]
            b = feats[order[i + 1].spotify_track_id]["median_dbfs"]
            if a is None or b is None:
                continue
            if abs(float(a) - float(b)) > LEVEL_GATE_THRESHOLD_DB:
                order[i], order[i + 1] = order[i + 1], order[i]
                swapped = True
        if not swapped:
            break
    return order


def mode_moshpit(songs: list, feats: dict, rng) -> list:
    """D-556: exactly opposite selection - greedy on maximum contrast: largest octave-aware
    BPM jump plus largest Camelot distance between neighbours. Missing data -> neutral 0."""
    remaining = list(songs)
    rng.shuffle(remaining)
    start = remaining.pop(0)
    out = [start]
    while remaining:
        cur = out[-1]
        cf = feats[cur.spotify_track_id]
        cur_bpm = cf["bpm"]
        cur_num = _camelot_of(cf)

        def contrast(cand):
            f = feats[cand.spotify_track_id]
            num = _camelot_of(f)
            dist = camelot_distance(cur_num, num) if (cur_num is not None and num is not None) else 0
            return bpm_octave_jump(cur_bpm, f["bpm"]) + 10.0 * dist

        best = max(remaining, key=contrast)
        remaining.remove(best)
        out.append(best)
    return out


def mode_grumpy(songs: list, feats: dict, rng) -> list:
    """D-557: anti-DJ - greedy on the MINIMUM harmonic compatibility, i.e. the largest
    Camelot jump between neighbours (the deliberately worst sequence). The objective value
    (sum of the Camelot distances) is returned for the audit proof."""
    remaining = list(songs)
    rng.shuffle(remaining)
    start = remaining.pop(0)
    out = [start]
    total_dist = 0
    while remaining:
        cur_num = _camelot_of(feats[out[-1].spotify_track_id])

        def badness(cand):
            num = _camelot_of(feats[cand.spotify_track_id])
            return camelot_distance(cur_num, num) if (cur_num is not None and num is not None) else 0

        worst = max(remaining, key=badness)
        total_dist += badness(worst)
        remaining.remove(worst)
        out.append(worst)
    return out, total_dist


_MODE_FUNCS = {
    "random": mode_random,
    "camelot": mode_camelot,
    "bpm_arc": mode_bpm_arc,
    "energy": mode_energy,
    "level_gate": mode_level_gate,
    "moshpit": mode_moshpit,
}


def order_for_mode(mode: str, songs: list, feats: dict, rng) -> tuple[list, dict]:
    """Dispatch one shuffle mode. Returns (ordered songs, extra result fields like the
    grumpy objective); the coldstart marker list is always included."""
    coldstart = [s.spotify_track_id for s in songs if feats[s.spotify_track_id]["coldstart"]]
    if mode == "grumpy":
        order, objective = mode_grumpy(songs, feats, rng)
        return order, {"coldstart": coldstart, "objective": objective}
    func = _MODE_FUNCS.get(mode)
    if func is None:
        raise ValueError(f"unknown shuffle mode: {mode}")
    return func(songs, feats, rng), {"coldstart": coldstart}
