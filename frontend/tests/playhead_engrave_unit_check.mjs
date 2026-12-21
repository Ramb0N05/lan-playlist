// D-626/D-635: unit check of the laser-engraver trigger logic and overlay geometry
// (frontend/src/lib/playheadEngrave.ts) - run with plain Node (type stripping),
// wired into ui_dom_check.py. Trigger rules: active only while recordingStatus ==
// "growing", only in modes initial/full_revalidation (never partial_refetch), only at
// >= 3 ADJACENT new blocks (ENG-2); in full_revalidation only blocks within +/-10 of
// the playhead block count (ENG-1); endBlock is the max eligible index. Geometry
// (D-635): the overlay spans between the playhead and the last block, lies left of
// the playhead when the blocks are behind it (sparkEdge "right"), and the sparks sit
// at the playhead edge.
import { engraveBlocks, engraveGeometry, ENGRAVE_WINDOW_BLOCKS, ENGRAVE_MIN_RUN } from "../src/lib/playheadEngrave.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

assert(ENGRAVE_WINDOW_BLOCKS === 10, "ENG-1: window is +/-10 blocks (+/-1 s at 100 ms)");
assert(ENGRAVE_MIN_RUN === 3, "ENG-2: minimum run is 3 adjacent blocks");

// not growing -> never active
assert(engraveBlocks({ recordMode: "initial", liveBlockIndices: [0, 1, 2, 3], playheadBlock: 2, recordingStatus: "complete" }).active === false, "complete -> inactive");
assert(engraveBlocks({ recordMode: "initial", liveBlockIndices: [0, 1, 2, 3], playheadBlock: 2, recordingStatus: null }).active === false, "null status -> inactive");

// partial_refetch -> never active (even with many blocks)
assert(engraveBlocks({ recordMode: "partial_refetch", liveBlockIndices: [0, 1, 2, 3, 4], playheadBlock: 2, recordingStatus: "growing" }).active === false, "partial_refetch -> never active");
assert(engraveBlocks({ recordMode: null, liveBlockIndices: [0, 1, 2], playheadBlock: 1, recordingStatus: "growing" }).active === false, "null mode -> inactive");

// initial: all live blocks count; 3 adjacent -> active
const r1 = engraveBlocks({ recordMode: "initial", liveBlockIndices: [10, 11, 12], playheadBlock: 5, recordingStatus: "growing" });
assert(r1.active === true && r1.endBlock === 12, "initial: 3 adjacent blocks anywhere -> active, endBlock = max");

// initial: only 2 adjacent -> not active
const r2 = engraveBlocks({ recordMode: "initial", liveBlockIndices: [10, 11], playheadBlock: 5, recordingStatus: "growing" });
assert(r2.active === false && r2.endBlock === 11, "initial: 2 adjacent -> inactive, endBlock still max");

// initial: 3 blocks but not adjacent -> not active
const r3 = engraveBlocks({ recordMode: "initial", liveBlockIndices: [10, 12, 14], playheadBlock: 5, recordingStatus: "growing" });
assert(r3.active === false, "initial: non-adjacent blocks -> inactive");

// full_revalidation: window +/-10 around the playhead only (ENG-1)
const r4 = engraveBlocks({ recordMode: "full_revalidation", liveBlockIndices: [40, 41, 42, 80, 81, 82], playheadBlock: 41, recordingStatus: "growing" });
assert(r4.active === true && r4.endBlock === 42, "full_revalidation: blocks at 80+ outside the window are ignored, endBlock stays 42");

// full_revalidation: 3 adjacent blocks OUTSIDE the window -> not active
const r5 = engraveBlocks({ recordMode: "full_revalidation", liveBlockIndices: [80, 81, 82], playheadBlock: 41, recordingStatus: "growing" });
assert(r5.active === false && r5.endBlock === -1, "full_revalidation: outside window -> inactive, endBlock -1");

// window edge: playheadBlock 50, blocks 40..42 (distance 8..10) count, 39 (distance 11) does not
const r6 = engraveBlocks({ recordMode: "full_revalidation", liveBlockIndices: [39, 40, 41, 42], playheadBlock: 50, recordingStatus: "growing" });
assert(r6.active === true && r6.endBlock === 42, "full_revalidation: distance <= 10 counts, 39 excluded but 40..42 form the run");

// empty live -> inactive
assert(engraveBlocks({ recordMode: "initial", liveBlockIndices: [], playheadBlock: 0, recordingStatus: "growing" }).active === false, "no live blocks -> inactive");

// D-635 geometry (duration 100000 ms -> one 100 ms block = 0.1 %)
// normal case: last block BEHIND the playhead -> overlay lies left of the playhead,
// its right edge is the playhead, sparks at the right edge
let g = engraveGeometry(50, 480, 100000); // endPct = 48.1 %
assert(Math.abs(g.leftPercent - 48.1) < 1e-9 && Math.abs(g.widthPercent - 1.9) < 1e-9, "D-635: blocks left of playhead -> overlay [endPct, percent]");
assert(g.sparkEdge === "right", "D-635: playhead is the right edge -> sparkEdge right");
assert(Math.abs(g.leftPercent + g.widthPercent - 50) < 1e-9, "D-635: overlay ends exactly at the playhead");
// blocks AHEAD of the playhead (anchor extrapolation at song start) -> overlay starts
// at the playhead, sparks at the left edge (playhead edge)
g = engraveGeometry(10, 200, 100000); // endPct = 20.1 %
assert(Math.abs(g.leftPercent - 10) < 1e-9 && Math.abs(g.widthPercent - 10.1) < 1e-9, "D-635: blocks ahead of playhead -> overlay [percent, endPct]");
assert(g.sparkEdge === "left", "D-635: playhead is the left edge -> sparkEdge left");
// playhead exactly at the last block end -> zero width (component renders null)
g = engraveGeometry(6.5, 129, 200000); // endMs = 13000 ms = 6.5 %
assert(g.widthPercent === 0 && g.sparkEdge === "right", "D-635: endPct == percent -> zero width, playhead right edge");
// width never exceeds the container
g = engraveGeometry(99, 1200, 100000); // endPct = 120.1 % > 100 %
assert(g.leftPercent === 99 && g.widthPercent === 1 && g.sparkEdge === "left", "D-635: width clamped to the container");
// zero duration -> no division by zero
g = engraveGeometry(10, 5, 0);
assert(g.leftPercent === 0 && g.widthPercent === 10 && g.sparkEdge === "right", "D-635: duration 0 -> endPct 0, no NaN");

if (failures) {
  console.error(`${failures} playhead_engrave_unit_check failure(s)`);
  process.exit(1);
}
console.log("playhead_engrave_unit_check: all trigger-rule cases passed");
