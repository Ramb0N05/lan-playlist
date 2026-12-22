// D-636: unit check of the SSE "blocks" delta builder (frontend/src/lib/liveBlocks.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. The delta carries the track it belongs to (backend >= 0.44.4): a delta
// of ANOTHER song (late delta of the previous song after a track change) must be skipped
// (null), a matching delta merges its samples/flags/analysis into the live patch. Deltas
// without the field (old backends) keep the previous behavior (always applied).
import { blocksDeltaPatch, stalePollOverlay, positionGuardState, LIVE_GUARD_KEYS } from "../src/lib/liveBlocks.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

const currentB = {
  spotify_track_id: "trkB",
  waveform_live: { "0": [0.6, 0.6] },
  waveform_flags: { "0": ["zaag"] },
  waveform_blocks_collected: 1,
};

// 1) matching track id -> samples merged into the existing live wave, frontier updated
{
  const p = blocksDeltaPatch(currentB, {
    samples: [[1, [0.7, 0.7]], [2, [0.8, 0.8]]],
    blocks_collected: 3,
    energy: 66,
    spotify_track_id: "trkB",
  });
  assert(p !== null, "matching track -> patch built");
  eq(p.waveform_live, { "0": [0.6, 0.6], "1": [0.7, 0.7], "2": [0.8, 0.8] }, "samples merged over the existing live wave");
  eq(p.waveform_blocks_collected, 3, "frontier applied");
  eq(p.waveform_energy, 66, "D-573: energy applied");
}

// 2) D-636: delta of the OLD song after a track change -> null (must not be merged)
{
  const p = blocksDeltaPatch(currentB, { samples: [[90, [0.9, 0.9]]], blocks_collected: 91, spotify_track_id: "trkA" });
  eq(p, null, "D-636: identity mismatch -> delta skipped");
}

// 3) D-636 backwards compatible: no spotify_track_id in the delta (old backend) -> applied
{
  const p = blocksDeltaPatch(currentB, { samples: [[1, [0.7, 0.7]]], blocks_collected: 2 });
  assert(p !== null, "no track id in delta -> applied (old backend)");
  eq(p.waveform_live, { "0": [0.6, 0.6], "1": [0.7, 0.7] }, "old-backend delta merges");
}

// 4) feature flags + key/mode/bpm ride with the delta (D-572/D-519)
{
  const p = blocksDeltaPatch(currentB, {
    samples: [[3, [0.5, 0.5]]],
    feature_flags: [[3, ["metal_wall"]]],
    blocks_collected: 4,
    bpm: 120,
    track_key: 9,
    track_mode: 0,
    spotify_track_id: "trkB",
  });
  eq(p.waveform_flags, { "0": ["zaag"], "3": ["metal_wall"] }, "D-572: flags merged");
  eq(p.waveform_bpm, 120, "D-519: bpm applied");
  eq(p.waveform_key, { key: 9, mode: 0 }, "D-519: key/mode applied");
}

// 5) null energy in the delta clears the live energy (D-573 backwards compatible)
{
  const p = blocksDeltaPatch(currentB, { samples: [], blocks_collected: 1, energy: null, spotify_track_id: "trkB" });
  eq(p.waveform_energy, null, "energy null applied");
  assert(!("waveform_bpm" in p), "missing bpm changes nothing");
}

// --- F1/F2: stalePollOverlay (D-509 guard overlay for stale status poll answers) ---
// guard state after a track_change to trkB plus one applied blocks delta of trkB
const guardPatch = { title: "Anderer", spotify_track_id: "trkB", song_id: 2, position_ms: 200, observed_at: "2026-12-22T01:00:10.000Z" };
const liveGuard = {
  waveform_live: { "0": [0.4, 0.4], "1": [0.4, 0.4], "2": [0.4, 0.4], "3": [0.4, 0.4], "4": [0.4, 0.4] },
  waveform_blocks_collected: 5,
  waveform_flags: null,
  waveform_record_mode: "initial",
  waveform_recording_status: null,
  waveform_key: null,
  waveform_bpm: null,
  waveform_energy: 61,
};
const SSE_AT = "2026-12-22T01:00:10.000Z";

// 6) F1/F2: fresh poll answer (observed_at >= newest SSE) -> no overlay
{
  const o = stalePollOverlay({ spotify_track_id: "trkB", observed_at: "2026-12-22T01:00:11.000Z", waveform_live: {}, waveform_blocks_collected: 0 }, SSE_AT, guardPatch, liveGuard);
  eq(o, null, "fresh poll answer -> no overlay");
}

// 7) F1: same-song stale poll answer served BEFORE the merge committed (empty live) must not
//    wipe the newer SSE blocks - union keeps the guard's blocks, frontier = max, mode kept
{
  const o = stalePollOverlay(
    { spotify_track_id: "trkB", observed_at: "2026-12-22T01:00:09.900Z", waveform_live: {}, waveform_blocks_collected: 0, waveform_record_mode: "initial", waveform_recording_status: null },
    SSE_AT, guardPatch, liveGuard,
  );
  assert(o !== null, "stale poll -> overlay built");
  eq(o.waveform_live, liveGuard.waveform_live, "F1: same-song stale poll keeps the SSE live blocks (no wipe)");
  eq(o.waveform_blocks_collected, 5, "F1: frontier is the max of poll and guard");
  eq(o.waveform_record_mode, "initial", "F1: record mode of the new song survives the stale poll");
  eq(o.spotify_track_id, "trkB", "identity guard applied");
  eq(o.observed_at, SSE_AT, "guard observed_at applied");
}

// 8) same-song stale poll with NEWER DB-backed blocks -> union keeps both, max frontier
{
  const pollLive = { "0": [0.4, 0.4], "1": [0.4, 0.4], "2": [0.4, 0.4], "3": [0.4, 0.4], "4": [0.4, 0.4], "5": [0.4, 0.4], "6": [0.4, 0.4] };
  const o = stalePollOverlay(
    { spotify_track_id: "trkB", observed_at: "2026-12-22T01:00:09.900Z", waveform_live: pollLive, waveform_blocks_collected: 7 },
    SSE_AT, guardPatch, liveGuard,
  );
  eq(o.waveform_live, pollLive, "same-song stale poll: union keeps poll blocks the guard does not know");
  eq(o.waveform_blocks_collected, 7, "frontier = max(poll 7, guard 5)");
}

// 9) F2: cross-song stale poll answer (OLD song) -> live guard wins outright, old blocks must
//    not leak into the new current
{
  const oldLive = Object.fromEntries(Array.from({ length: 100 }, (_, i) => [String(i), [0.9, 0.9]]));
  const o = stalePollOverlay(
    { spotify_track_id: "trkA", observed_at: "2026-12-22T01:00:09.800Z", waveform_live: oldLive, waveform_blocks_collected: 100, waveform_record_mode: "initial" },
    SSE_AT, guardPatch, liveGuard,
  );
  assert(o !== null, "cross-song stale poll -> overlay built");
  eq(o.waveform_live, liveGuard.waveform_live, "F2: old song's live blocks do not leak into the new current");
  eq(o.waveform_blocks_collected, 5, "F2: old song's frontier does not leak");
  eq(o.waveform_record_mode, "initial", "F2: new song's record mode kept");
  eq(o.spotify_track_id, "trkB", "F2: new song identity kept over the old song's poll");
  eq(o.title, "Anderer", "F2: new title kept");
}

// 10) no live guard yet (only identity guard) -> identity overlay only
{
  const o = stalePollOverlay({ spotify_track_id: "trkA", observed_at: "2026-12-22T01:00:09.800Z", waveform_live: { "0": [0.9, 0.9] } }, SSE_AT, guardPatch, null);
  assert(o !== null, "stale poll without live guard -> identity overlay");
  eq(o.spotify_track_id, "trkB", "identity guard applied");
  assert(!("waveform_live" in o), "no live guard -> no live fields overlaid");
}

// 11) LIVE_GUARD_KEYS covers exactly the live fields of the guard
{
  eq([...LIVE_GUARD_KEYS].sort(), ["waveform_bpm", "waveform_blocks_collected", "waveform_energy", "waveform_flags", "waveform_key", "waveform_live", "waveform_record_mode", "waveform_recording_status"].sort(), "LIVE_GUARD_KEYS list");
}

// --- D-639 (F2 residual): positionGuardState - a REJECTED (mismatched) position event must
//    not enter the D-509 guard, only an applied one may update it ---
// 12) mismatch -> guard state returned unchanged (old song's stale position must not be
//     overlaid into the new current by the next poll/refetch answer)
{
  const last = { patch: { spotify_track_id: "trkB", position_ms: 700, observed_at: "2026-12-22T01:00:11.000Z" }, observedAt: "2026-12-22T01:00:11.000Z" };
  const out = positionGuardState(last, { position_ms: 99999, is_playing: true, observed_at: "2026-12-22T01:00:13.000Z" }, true);
  eq(out, last, "D-639: mismatched position event leaves the guard untouched");
}

// 13) applied -> position fields merged into the guard, observedAt advanced
{
  const last = { patch: { spotify_track_id: "trkB", position_ms: 700, observed_at: "2026-12-22T01:00:11.000Z" }, observedAt: "2026-12-22T01:00:11.000Z" };
  const out = positionGuardState(last, { position_ms: 900, is_playing: true, observed_at: "2026-12-22T01:00:12.000Z" }, false);
  eq(out.patch.position_ms, 900, "applied event updates guard position_ms");
  eq(out.patch.progress_ms, 900, "progress_ms follows position_ms");
  eq(out.patch.is_playing, true, "is_playing updated");
  eq(out.patch.spotify_track_id, "trkB", "D-632: identity fields from earlier events stay in the guard");
  eq(out.observedAt, "2026-12-22T01:00:12.000Z", "observedAt advanced to the event's");
}

// 14) applied event without observed_at keeps the previous observedAt
{
  const last = { patch: null, observedAt: "2026-12-22T01:00:11.000Z" };
  const out = positionGuardState(last, { position_ms: 950, is_playing: false, observed_at: null }, false);
  eq(out.observedAt, "2026-12-22T01:00:11.000Z", "missing observed_at keeps the previous guard timestamp");
  eq(out.patch.position_ms, 950, "position still merged");
}

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("live_blocks_unit_check: all assertions passed");
