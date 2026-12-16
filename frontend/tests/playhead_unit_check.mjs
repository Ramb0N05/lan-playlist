// D-565: unit check of the shared playhead percentage helper
// (frontend/src/lib/playhead.ts) - run with plain Node (type stripping), wired into
// ui_dom_check.py so it runs in the ui-tests CI job. Core properties: percent is
// progress/duration in 0..100, clamped at 100, and 0 for duration <= 0 / NaN / negative.
import { playheadPercent } from "../src/lib/playhead.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// 1) normal mid-song position
assert(playheadPercent(30_000, 200_000) === 15, "30s of 200s must be 15%");
assert(Math.abs(playheadPercent(13_000, 200_000) - 6.5) < 1e-9, "13s of 200s must be 6.5%");

// 2) clamped at 100 (progress beyond duration)
assert(playheadPercent(250_000, 200_000) === 100, "progress > duration must clamp to 100");
assert(playheadPercent(200_000, 200_000) === 100, "progress == duration must be 100");

// 3) zero / invalid duration -> 0 (never a bogus marker position)
assert(playheadPercent(5_000, 0) === 0, "duration 0 must be 0%");
assert(playheadPercent(5_000, -1) === 0, "negative duration must be 0%");
assert(playheadPercent(5_000, NaN) === 0, "NaN duration must be 0%");

// 4) start of song and negative/NaN progress -> 0
assert(playheadPercent(0, 200_000) === 0, "0 progress must be 0%");
assert(playheadPercent(-100, 200_000) === 0, "negative progress must clamp to 0");
assert(playheadPercent(NaN, 200_000) === 0, "NaN progress must be 0%");

if (failures) {
  console.error(`${failures} playhead check(s) failed`);
  process.exit(1);
}
console.log("playhead_unit_check: all checks passed");
