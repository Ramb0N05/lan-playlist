// D-543: unit check of the pure dBFS logic (frontend/src/lib/dbfs.ts) - run with plain
// Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests CI job.
// Covers: mono block level (l + r) / 2 and 20*log10(level), level <= 0 -> null, median
// over all present blocks, the [i-2, i+2] playhead window clamped at both song ends, the
// initial-recording fallback (last min(5, present) recorded blocks), empty input, and the
// display rounding (one decimal, German decimal comma, ASCII hyphen).
import { blockLevelDbfs, medianDbfs, currentDbfs, formatDbfs } from "../src/lib/dbfs.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const near = (a, b, eps = 1e-9) => a !== null && Math.abs(a - b) < eps;
const DB = (v) => 20 * Math.log10(v);

// 1) block level: mono (l + r) / 2, dBFS = 20*log10(level)
assert(near(blockLevelDbfs([0.5, 0.5]), DB(0.5)), `block [0.5,0.5] -> ${DB(0.5)}, got ${blockLevelDbfs([0.5, 0.5])}`);
assert(near(blockLevelDbfs([0.2, 0.4]), DB(0.3)), `block [0.2,0.4] -> mono 0.3, got ${blockLevelDbfs([0.2, 0.4])}`);
assert(near(blockLevelDbfs(0.25), DB(0.25)), `scalar 0.25 upmixed, got ${blockLevelDbfs(0.25)}`);
// level <= 0 -> no value
assert(blockLevelDbfs([0, 0]) === null, "level 0 -> null");
assert(blockLevelDbfs([0, 0.0]) === null, "level 0 -> null");
assert(blockLevelDbfs([-0.1, 0.1]) === null, "level <= 0 -> null");

// 2) median over all present blocks, null blocks skipped, empty -> null
{
  // levels 0.1, 0.2, 0.3 -> dBFS strictly increasing; median = middle value
  const raw = [[0.1, 0.1], null, [0.3, 0.3], [0.2, 0.2]];
  assert(near(medianDbfs(raw), DB(0.2)), `median of 0.1/0.2/0.3 must be dB(0.2), got ${medianDbfs(raw)}`);
  // even count -> mean of the two middle values
  const raw4 = [[0.1, 0.1], [0.2, 0.2], [0.3, 0.3], [0.4, 0.4]];
  assert(near(medianDbfs(raw4), (DB(0.2) + DB(0.3)) / 2), `even median, got ${medianDbfs(raw4)}`);
  assert(medianDbfs([]) === null, "empty -> null");
  assert(medianDbfs([null, null]) === null, "all null -> null");
  assert(medianDbfs([[0, 0], [0.5, 0.5]]) !== null && near(medianDbfs([[0, 0], [0.5, 0.5]]), DB(0.5)), "zero blocks skipped, not fatal");
}

// 3) playhead window [i-2, i+2], median over the present blocks in the window
{
  // 9 blocks, level 0.1 * (i+1) -> dBFS increasing; playhead i=4 -> window 2..6 -> median block 4
  const raw = Array.from({ length: 9 }, (_, i) => [0.1 * (i + 1), 0.1 * (i + 1)]);
  assert(near(currentDbfs(raw, 4, false), DB(0.5)), `window median at i=4 must be dB(0.5), got ${currentDbfs(raw, 4, false)}`);
  // window skips null blocks: hole at the middle block -> median of the remaining 4
  const rawHole = raw.map((v, i) => (i === 4 ? null : v));
  const expected = (DB(0.4) + DB(0.6)) / 2; // window blocks 2,3,5,6 -> middle two 0.4 and 0.6
  assert(near(currentDbfs(rawHole, 4, false), expected), `window with hole, got ${currentDbfs(rawHole, 4, false)}, want ${expected}`);
}

// 4) clamping at the song start/end: i=0 -> [0,2], i=N-1 -> [N-3,N-1]
{
  const raw = Array.from({ length: 10 }, (_, i) => [0.1 * (i + 1), 0.1 * (i + 1)]);
  assert(near(currentDbfs(raw, 0, false), DB(0.2)), `clamp start: median of blocks 0..2 = dB(0.2), got ${currentDbfs(raw, 0, false)}`);
  assert(near(currentDbfs(raw, 9, false), DB(0.9)), `clamp end: median of blocks 7..9 = dB(0.9), got ${currentDbfs(raw, 9, false)}`);
  // playhead beyond the song clamps to the last block
  assert(near(currentDbfs(raw, 999, false), DB(0.9)), `playhead beyond end clamps, got ${currentDbfs(raw, 999, false)}`);
}

// 5) initial recording fallback: last min(5, present) recorded blocks up to i
{
  const raw = Array.from({ length: 40 }, (_, i) => [0.1, 0.1]);
  // all equal -> any window gives the same value; use distinct levels to see the window
  const raw2 = Array.from({ length: 40 }, (_, i) => [0.01 * (i + 1), 0.01 * (i + 1)]);
  // i=35 -> initial window = blocks 31..35 -> median block 33 -> dB(0.34)
  assert(near(currentDbfs(raw2, 35, true), DB(0.34)), `initial window 31..35, got ${currentDbfs(raw2, 35, true)}, want ${DB(0.34)}`);
  // normal window at i=35 would be 33..37 -> median 35 -> dB(0.36) - must differ
  assert(near(currentDbfs(raw2, 35, false), DB(0.36)), `normal window 33..37, got ${currentDbfs(raw2, 35, false)}, want ${DB(0.36)}`);
  // fewer than 5 recorded blocks present -> median over the present ones (i=2 -> blocks 0..2)
  assert(near(currentDbfs(raw2, 2, true), DB(0.02)), `initial with 3 present blocks, got ${currentDbfs(raw2, 2, true)}`);
  // holes before i: only present blocks count (blocks 0..4 present, 5..9 missing, i=9 -> last 5 present = 0..4)
  const rawHoles = raw2.map((v, i) => (i >= 5 && i <= 9 ? null : v));
  assert(near(currentDbfs(rawHoles, 9, true), DB(0.03)), `initial with holes: last 5 present = 0..4, median block 2, got ${currentDbfs(rawHoles, 9, true)}`);
}

// 6) empty / no values -> null
assert(currentDbfs([], 0, false) === null, "empty input -> null");
assert(currentDbfs([null, null, null], 1, false) === null, "all null -> null");
assert(currentDbfs([null, null, null], 1, true) === null, "all null initial -> null");

// 7) rounding + German decimal comma + ASCII hyphen
assert(formatDbfs(-18.34) === "-18,3", `format -18.34 -> "-18,3", got ${formatDbfs(-18.34)}`);
assert(formatDbfs(-18.35) === "-18,4" || formatDbfs(-18.35) === "-18,3", `rounding -18.35: ${formatDbfs(-18.35)}`);
assert(formatDbfs(-6.0206) === "-6,0", `format dB(0.5) -> "-6,0", got ${formatDbfs(-6.0206)}`);
assert(formatDbfs(0) === "0,0", `format 0 -> "0,0", got ${formatDbfs(0)}`);
assert(formatDbfs(-0.04) === "0,0" || formatDbfs(-0.04) === "-0,0", `tiny negative: ${formatDbfs(-0.04)}`);
assert(!formatDbfs(-18.34).includes(".") && formatDbfs(-18.34).charCodeAt(0) === 45, "ASCII hyphen, comma decimal");

if (failures) {
  console.error(`${failures} dbfs check(s) failed`);
  process.exit(1);
}
console.log("dbfs_unit_check: all checks passed");
