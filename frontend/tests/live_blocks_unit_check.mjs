// D-636: unit check of the SSE "blocks" delta builder (frontend/src/lib/liveBlocks.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. The delta carries the track it belongs to (backend >= 0.44.4): a delta
// of ANOTHER song (late delta of the previous song after a track change) must be skipped
// (null), a matching delta merges its samples/flags/analysis into the live patch. Deltas
// without the field (old backends) keep the previous behavior (always applied).
import { blocksDeltaPatch } from "../src/lib/liveBlocks.ts";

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

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("live_blocks_unit_check: all assertions passed");
