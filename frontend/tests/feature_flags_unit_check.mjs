// D-572 (F5): unit check of the feature-group logic (frontend/src/lib/featureFlags.ts) - run
// with plain Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests CI job.
// Covers the boundary cases: majority exactly 50% -> no majority (priority decides), merge gap
// exactly as long as the shorter group -> NO merge (strictly smaller), gap < shorter -> merge
// (transitive), icon only at >= 24 device px total width, icon side = min(group width, min bar
// height of the group - 3) centered on y = 50 (D-604: never overflows the bars below),
// multi-flag blocks count for each flag, null flags -> no groups.
import {
  buildFeatureGroups,
  groupWinner,
  computeGroupIconGeometries,
  computeGroupIconGeometriesCss,
  tintForBlock,
  tintColor,
  blockTintInfo,
  mergeTintInfos,
  FEATURE_COLORS,
  FEATURE_TINT_MIX_PCT,
  FEATURE_FLAG_PRIORITY,
  GROUP_ICON_MIN_PX,
  GROUP_ICON_HEIGHT_MARGIN_PX,
} from "../src/lib/featureFlags.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

// 1) null / empty flags -> no groups
assert(buildFeatureGroups(null).length === 0, "null flags -> no groups");
assert(buildFeatureGroups({}).length === 0, "empty flags -> no groups");
assert(buildFeatureGroups({ "5": [] }).length === 0, "flag block with empty list is not a group");

// 2) maximal runs: adjacent flag blocks form one group, a gap splits groups
{
  const flags = { 0: ["zaag"], 1: ["zaag"], 2: ["zaag"], 5: ["metal_wall"], 6: ["metal_wall"] };
  const groups = buildFeatureGroups(flags);
  eq(groups.map((g) => [g.start, g.end, g.winner]), [[0, 2, "zaag"], [5, 6, "metal_wall"]], "two runs");
}

// 3) winner: strict majority > 50% wins; exactly 50% is NO majority -> max count + priority
{
  // 4 blocks, zaag on 2 (exactly 50%) and triplet_kick on 2 (exactly 50%) -> no majority; tie 2:2 -> priority ZAAG
  const blockFlags = new Map([[0, new Set(["zaag"])], [1, new Set(["zaag"])], [2, new Set(["triplet_kick"])], [3, new Set(["triplet_kick"])]]);
  eq(groupWinner(blockFlags, 0, 3), "zaag", "50% zaag + 50% triplet -> priority ZAAG");
  // 5 blocks, zaag on 3 (>50%) -> zaag even though triplet on 2
  const bf2 = new Map([[0, new Set(["zaag"])], [1, new Set(["zaag"])], [2, new Set(["zaag"])], [3, new Set(["triplet_kick"])], [4, new Set(["triplet_kick"])]]);
  eq(groupWinner(bf2, 0, 4), "zaag", "3/5 zaag > 50% wins");
  // no majority, max count decides: metal_wall on 3, zaag on 2 of 6 -> metal_wall (3 > 2, no priority needed)
  const bf3 = new Map([[0, new Set(["metal_wall"])], [1, new Set(["metal_wall"])], [2, new Set(["metal_wall"])], [3, new Set(["zaag"])], [4, new Set(["zaag"])], [5, new Set()]]);
  eq(groupWinner(bf3, 0, 5), "metal_wall", "max count wins without majority");
  // multi-flag block counts for EACH flag: 2 blocks, one with [zaag, triplet_kick] one with [triplet_kick]
  // -> triplet 2/2 = 100% > 50% wins; zaag 1/2 = 50% no majority
  const bf4 = new Map([[0, new Set(["zaag", "triplet_kick"])], [1, new Set(["triplet_kick"])]]);
  eq(groupWinner(bf4, 0, 1), "triplet_kick", "multi-flag block counts for each flag");
}

// 4) merging: gap < min(lenA, lenB) merges (transitive), gap == min(lenA, lenB) does NOT (strictly smaller)
{
  // A: blocks 0..3 (len 4), gap 3 blocks (4,5,6), B: blocks 7..10 (len 4) -> gap 3 < 4 -> merge, span 0..10
  const flags = {};
  for (const b of [0, 1, 2, 3, 7, 8, 9, 10]) flags[b] = ["zaag"];
  const groups = buildFeatureGroups(flags);
  eq(groups.length, 1, "gap 3 < len 4 merges");
  eq([groups[0].start, groups[0].end], [0, 10], "merged span includes the gap");
  // gap exactly as long as the shorter group: A len 4 (0..3), gap 4 (4..7), B len 4 (8..11) -> 4 < 4 false -> NO merge
  const flags2 = {};
  for (const b of [0, 1, 2, 3, 8, 9, 10, 11]) flags2[b] = ["zaag"];
  eq(buildFeatureGroups(flags2).length, 2, "gap == shorter length -> no merge (strictly smaller)");
  // transitive: A len 6 (0..5), gap 2, B len 2 (8..9), gap 1, C len 2 (11..12): A+B merge (2<2? no -> 2 < min(6,2)=2 false!) 
  // use: A len 6 (0..5), gap 1 (6), B len 2 (7..8) -> 1 < 2 merge -> span 0..8 (len 9); then gap 1 (9), C len 2 (10..11) -> 1 < min(9,2)=2 -> merge
  const flags3 = {};
  for (const b of [0, 1, 2, 3, 4, 5, 7, 8, 10, 11]) flags3[b] = ["zaag"];
  const g3 = buildFeatureGroups(flags3);
  eq(g3.length, 1, "transitive merge");
  eq([g3[0].start, g3[0].end], [0, 11], "transitive merged span");
}

// 5) tint: blocks of a (merged) group incl. gap blocks are tinted with the winner color; others not
{
  const flags = {};
  for (const b of [0, 1, 2, 3, 7, 8, 9, 10]) flags[b] = ["zaag"];
  const groups = buildFeatureGroups(flags); // one merged group 0..10, winner zaag
  assert(tintForBlock(groups, 5) === "zaag", "gap block inside merged group is tinted");
  assert(tintForBlock(groups, 11) === null, "block outside any group not tinted");
  eq(tintColor("zaag"), `color-mix(in srgb, ${FEATURE_COLORS.zaag} ${FEATURE_TINT_MIX_PCT}%, currentColor)`, "tint mixes winner color into currentColor");
}

// column factory: full-height bars by default (value [255, 255] -> hl = hr = 50 viewBox units
// -> total bar height = 100 units = the whole block-area height in device px)
const mkCols = (n, w, value = [255, 255]) =>
  Array.from({ length: n }, (_, c) => ({ x: c * w, width: w, blockStart: c, blockEnd: c + 1, value }));

// 6) icon geometry: min 24 px total width, square side = min(widthPx, minBarHeightDevPx - 3), centered on y = 50
{
  // columns: 100 device px wide card, 10 columns of 10 px covering blocks 0..9
  const columns = mkCols(10, 10);
  const flags = {};
  for (const b of [0, 1]) flags[b] = ["zaag"]; // group span blocks 0..1 -> width 20 px < 24 -> no icon
  let geos = computeGroupIconGeometries(buildFeatureGroups(flags), columns, 72);
  eq(geos.length, 0, "width 20 px < 24 px -> no icon");
  for (const b of [0, 1, 2]) flags[b] = ["zaag"]; // width 30 px >= 24 -> icon
  geos = computeGroupIconGeometries(buildFeatureGroups(flags), columns, 72);
  eq(geos.length, 1, "width 30 px >= 24 px -> icon");
  const g = geos[0];
  eq(g.widthPx, 30, "group width in device px");
  // side = min(30, 72 - 3) = 30 px -> viewBox units: 30 * 100 / 72
  const sizeVb = (30 * 100) / 72;
  assert(Math.abs(g.size - sizeVb) < 1e-9, "icon side = min(group width, height - 3)");
  assert(Math.abs(g.y + g.size / 2 - 50) < 1e-9, "icon center exactly on y = 50");
  assert(Math.abs(g.x + g.size / 2 - 15) < 1e-9, "icon horizontally centered in the group (center x = 15)");
  // exactly 24 px -> icon; height-limited: wide group, small height -> side = height - 3
  const flags24 = {};
  for (const b of [0, 1, 2]) flags24[b] = ["metal_wall"]; // 30 px... use 24 px: blocks 0..1 + col width 12
  const cols24 = mkCols(10, 12);
  const f24 = { 0: ["zaag"], 1: ["zaag"] }; // width 24 px exactly
  geos = computeGroupIconGeometries(buildFeatureGroups(f24), cols24, 72);
  eq(geos.length, 1, "exactly 24 px -> icon rendered");
  const f23 = { 0: ["zaag"], 1: ["zaag"] };
  const cols23 = mkCols(10, 11); // 22 px
  eq(computeGroupIconGeometries(buildFeatureGroups(f23), cols23, 72).length, 0, "22 px < 24 px -> no icon");
  // height-limited: group 80 px wide, block area 40 px high, full bars -> side = 37 px -> viewBox 92.5
  const colsWide = mkCols(10, 8);
  const fWide = {};
  for (let b = 0; b < 10; b++) fWide[b] = ["reverse_bass"]; // 80 px
  geos = computeGroupIconGeometries(buildFeatureGroups(fWide), colsWide, 40);
  eq(geos.length, 1, "wide group icon");
  assert(Math.abs(geos[0].size - ((40 - GROUP_ICON_HEIGHT_MARGIN_PX) * 100) / 40) < 1e-9, "icon side = block height - 3 when width is larger");
  assert(Math.abs(geos[0].y - (50 - geos[0].size / 2)) < 1e-9, "icon top = 50 - size/2");
}

// 7) D-574: blockTintInfo - per-block tint, single flag -> one color + tooltip; multi flag
//    -> gradient colors in FEATURE_FLAG_PRIORITY order + comma-joined tooltip; no flag -> null
{
  const flags = { 3: ["zaag"], 4: ["metal_wall", "zaag"], 5: [], 6: ["unknown_flag"] };
  const single = blockTintInfo(flags, 3);
  eq(single.flags, ["zaag"], "single flag flags");
  eq(single.colors, [FEATURE_COLORS.zaag], "single flag -> one gradient color");
  eq(single.tooltip, "zaag", "single flag tooltip");
  const multi = blockTintInfo(flags, 4);
  eq(multi.flags, ["zaag", "metal_wall"], "multi flag ordered by priority (zaag before metal_wall)");
  eq(multi.colors, [FEATURE_COLORS.zaag, FEATURE_COLORS.metal_wall], "multi flag gradient stops in priority order");
  eq(multi.tooltip, "zaag, metal_wall", "multi flag tooltip lists the block's flags");
  assert(blockTintInfo(flags, 2) === null, "block without flags -> null (neutral)");
  assert(blockTintInfo(flags, 5) === null, "block with empty flag list -> null");
  assert(blockTintInfo(flags, 6) === null, "block with only unknown flags -> null");
  assert(blockTintInfo(null, 3) === null, "null flags map -> null");
  // priority order is ZAAG -> TRIPLET_KICK -> REVERSE_BASS -> METAL_WALL regardless of input order
  const all = blockTintInfo({ 0: ["metal_wall", "reverse_bass", "triplet_kick", "zaag"] }, 0);
  eq(all.flags, [...FEATURE_FLAG_PRIORITY], "all four flags in priority order");
  eq(all.tooltip, "zaag, triplet_kick, reverse_bass, metal_wall", "tooltip in priority order");
}

// 8) D-574: mergeTintInfos - union of covered blocks' flags in priority order (aggregated
//    column), empty -> null
{
  const a = blockTintInfo({ 0: ["zaag"] }, 0);
  const b = blockTintInfo({ 1: ["metal_wall"] }, 1);
  const m = mergeTintInfos([a, b, null]);
  eq(m.flags, ["zaag", "metal_wall"], "merged column flags in priority order");
  eq(m.tooltip, "zaag, metal_wall", "merged column tooltip");
  assert(mergeTintInfos([null, null]) === null, "no flagged blocks -> null (neutral column)");
  assert(mergeTintInfos([]) === null, "empty -> null");
  const same = mergeTintInfos([a, blockTintInfo({ 2: ["zaag"] }, 2)]);
  eq(same.flags, ["zaag"], "same flag twice -> single color (solid tint, no gradient)");
}

// 9) D-583: computeGroupIconGeometriesCss - css-px overlay geometry; 1 unit = 1 css px in
//    both axes, so the icon is exactly square on screen even when the bars svg stretches
{
  // columns in device px (dpr = 2): 10 columns of 20 device px = 10 css px covering blocks 0..9
  const dpr = 2;
  const columns = mkCols(10, 20);
  const cssHeight = 36; // -> 72 device px block area
  // group blocks 0..2 -> 60 device px = 30 css px wide, >= 24 device px -> icon
  const flags = { 0: ["zaag"], 1: ["zaag"], 2: ["zaag"] };
  const geos = computeGroupIconGeometriesCss(buildFeatureGroups(flags), columns, cssHeight, dpr);
  eq(geos.length, 1, "D-583: 60 device px >= 24 -> icon");
  const g = geos[0];
  // side = min(60, 72 - 3) = 60 device px -> 30 css px (square: equal in x and y units)
  assert(Math.abs(g.size - 30) < 1e-9, "D-583: icon side 30 css px (square, not stretched)");
  assert(Math.abs(g.y + g.size / 2 - cssHeight / 2) < 1e-9, "D-583: icon centered on the css midline");
  assert(Math.abs(g.x + g.size / 2 - 15) < 1e-9, "D-583: icon horizontally centered in the group (center 15 css px)");
  eq(g.widthPx, 30, "D-583: group width in css px");
  // threshold stays in device px: 22 device px < 24 -> no icon even at dpr = 1
  const cols23 = mkCols(10, 11);
  eq(computeGroupIconGeometriesCss(buildFeatureGroups({ 0: ["zaag"], 1: ["zaag"] }), cols23, 36, 1).length, 0, "D-583: 22 device px < 24 -> no icon");
  // height-limited at dpr = 2: block area 40 css px = 80 device px, wide group -> side = 77 device px = 38.5 css px
  const colsWide = mkCols(10, 16); // 160 device px
  const fWide = {};
  for (let b = 0; b < 10; b++) fWide[b] = ["reverse_bass"];
  const wide = computeGroupIconGeometriesCss(buildFeatureGroups(fWide), colsWide, 40, 2);
  eq(wide.length, 1, "D-583: wide group icon");
  assert(Math.abs(wide[0].size - (80 - GROUP_ICON_HEIGHT_MARGIN_PX) / 2) < 1e-9, "D-583: side = min(width, height - 3) in device px, converted to css px");
}

// 10) D-604: icon side = min(group width, MIN bar height of the group - 3) in device px -
//     the icon never vertically overflows the underlying bars; low-amplitude passages
//     shrink the icon automatically; all-null group -> no icon; side <= 0 -> no icon
{
  const hDev = 72; // block area 72 device px (100 viewBox units)
  // bar height of a column in device px: (hl + hr) * hDev / 100, hl/hr = max(0.5, v*50/255)
  const barDev = (v) => (Math.max(0.5, (v[0] * 50) / 255) + Math.max(0.5, (v[1] * 50) / 255)) * hDev / 100;
  // low amplitude: value [26, 26] -> hl = hr = 5.098 -> bar 10.196 units -> 7.34 device px
  const low = [26, 26];
  const colsLow = mkCols(10, 10, low); // every column low
  const fLow = {};
  for (let b = 0; b < 4; b++) fLow[b] = ["zaag"]; // 40 device px wide group
  let geos = computeGroupIconGeometries(buildFeatureGroups(fLow), colsLow, hDev);
  eq(geos.length, 1, "D-604: wide-enough low-amplitude group still gets an icon (smaller)");
  const minBar = barDev(low); // 7.34 dev px
  const expectSideVb = ((minBar - GROUP_ICON_HEIGHT_MARGIN_PX) * 100) / hDev;
  assert(Math.abs(geos[0].size - expectSideVb) < 1e-9, `D-604: side = minBarHeight - 3 (got ${geos[0].size}, want ${expectSideVb})`);
  assert(geos[0].size < (40 * 100) / hDev, "D-604: low-amplitude icon smaller than its group width");
  assert(geos[0].size <= (minBar - GROUP_ICON_HEIGHT_MARGIN_PX) * 100 / hDev + 1e-9, "D-604: icon never exceeds min bar height - margin");
  // mixed heights: one full column + one low column in the group -> min wins
  const colsMix = Array.from({ length: 10 }, (_, c) => ({
    x: c * 10, width: 10, blockStart: c, blockEnd: c + 1, value: c === 2 ? low : [255, 255],
  }));
  geos = computeGroupIconGeometries(buildFeatureGroups(fLow), colsMix, hDev);
  eq(geos.length, 1, "D-604: mixed group icon");
  assert(Math.abs(geos[0].size - expectSideVb) < 1e-9, "D-604: the LOWEST bar of the group limits the side");
  // all-null columns in the group -> no bars -> no icon
  const colsNull = mkCols(10, 10, null);
  eq(computeGroupIconGeometries(buildFeatureGroups(fLow), colsNull, hDev).length, 0, "D-604: group without any bar -> no icon");
  // bars too low for the margin (bar 1 unit = 0.72 dev px -> side negative) -> no icon
  const colsTiny = mkCols(10, 10, [1, 1]);
  eq(computeGroupIconGeometries(buildFeatureGroups(fLow), colsTiny, hDev).length, 0, "D-604: side <= 0 -> no icon");
  // css variant: same rule, side in css px at dpr = 2 (hDev = 144 for cssHeight 72)
  const geosCss = computeGroupIconGeometriesCss(buildFeatureGroups(fLow), mkCols(10, 20, low), 72, 2);
  eq(geosCss.length, 1, "D-604: css variant renders the low-amplitude icon");
  const minBarCss = (barDev(low) * 2); // device px at hDev = 144
  assert(Math.abs(geosCss[0].size - (minBarCss - GROUP_ICON_HEIGHT_MARGIN_PX) / 2) < 1e-9, "D-604: css side = (minBarDev - 3) / dpr");
  assert(Math.abs(geosCss[0].y + geosCss[0].size / 2 - 36) < 1e-9, "D-604: css icon centered on the css midline");
}

if (failures > 0) {
  console.error(`${failures} feature_flags_unit_check assertion(s) failed`);
  process.exit(1);
}
console.log("feature_flags_unit_check: all assertions passed");
