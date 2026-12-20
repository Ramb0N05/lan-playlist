// D-572 (F5): song-feature flag groups for the waveform visualization. Pure logic, node-testable
// like lib/progress.ts. Input: the per-block flags of one track ({ "<blockIdx>": [flags] } | null,
// null = no flag data -> no groups) plus the columns of computeWaveformLayout (device pixels).
//
// Group formation: a group is a MAXIMAL run of directly adjacent blocks with at least one flag.
// Winner flag per group, first hit wins:
//   1. a flag carried by MORE than 50% of the group's blocks (strict majority over the span
//      end-start+1; a block with several flags counts for each) wins - checked in priority order;
//   2. else the flags with the highest block count in the group; ties broken by the fixed
//      priority ZAAG -> TRIPLET_KICK -> REVERSE_BASS -> METAL_WALL.
// Merging: two adjacent groups merge when the number of separating (gap) blocks is STRICTLY
// smaller than the block count of the shorter group (gap < min(lenA, lenB), len = span length);
// left-to-right iteration, a merged group counts with its total span (first..last block, gaps
// included) for further comparisons - transitive until no merge applies.

// PLG-ANF-011 (MOD-F2): the core defaults live in lib/featureCatalog.ts; the runtime
// catalog merges plugin-contributed flags from GET /api/features on top. The exports
// below stay as the core fallback (also used by the node unit checks).
import {
  CORE_FEATURE_FLAGS,
  CORE_FEATURE_COLORS,
  CORE_FEATURE_FLAG_PRIORITY,
  catalogPriority,
  catalogColor,
  isKnownFlag,
} from "./featureCatalog.ts";

export const FEATURE_FLAGS = CORE_FEATURE_FLAGS;
export type FeatureFlag = (typeof FEATURE_FLAGS)[number];

// fixed winner priority (D-572): ZAAG -> TRIPLET_KICK -> REVERSE_BASS -> METAL_WALL
export const FEATURE_FLAG_PRIORITY: readonly string[] = CORE_FEATURE_FLAG_PRIORITY;

// winner tint colors (D-572): zaag red, metal_wall orange, triplet_kick purple, reverse_bass blue
export const FEATURE_COLORS: Record<string, string> = CORE_FEATURE_COLORS;

// dezent tint: the bar keeps its original color, the winner color is mixed in at this share
export const FEATURE_TINT_MIX_PCT = 20; // color-mix(in srgb, <winner> 20%, currentColor)

// an SVG icon is rendered per (merged) group only when its total width reaches this many
// DEVICE pixels; the icon is square, side = min(group width px, block-area height px - 3)
export const GROUP_ICON_MIN_PX = 24;
export const GROUP_ICON_HEIGHT_MARGIN_PX = 3;

export type FlagMap = Record<string, readonly string[]>;

export interface FeatureGroup {
  start: number; // first block index of the span (inclusive)
  end: number; // last block index of the span (inclusive, gap blocks included after merging)
  winner: string; // winning flag name (core or plugin-contributed, PLG-ANF-011)
}

function isFlag(f: string): boolean {
  return isKnownFlag(f); // PLG-ANF-011: catalog-aware (core + plugin flags)
}

// winner of one group span: strict majority first (priority order), else max count (priority tiebreak)
export function groupWinner(blockFlags: Map<number, Set<string>>, start: number, end: number): string {
  const span = end - start + 1;
  const countOf = (f: string) => {
    let c = 0;
    for (let b = start; b <= end; b++) if (blockFlags.get(b)?.has(f)) c++;
    return c;
  };
  const priority = catalogPriority(); // PLG-ANF-011: runtime catalog order
  for (const f of priority) {
    if (countOf(f) > span / 2) return f; // step 1: >50% wins, first hit in priority order
  }
  let best: string = priority[0];
  let bestCount = -1;
  for (const f of priority) {
    const c = countOf(f);
    if (c > bestCount) {
      best = f;
      bestCount = c;
    }
  }
  return best; // step 2: highest count, ties resolved by priority order
}

// build the (merged) feature groups of one track; null/empty flags -> []
export function buildFeatureGroups(flags: FlagMap | null | undefined): FeatureGroup[] {
  if (!flags) return [];
  const blockFlags = new Map<number, Set<string>>();
  for (const [k, v] of Object.entries(flags)) {
    const idx = Number(k);
    if (!Number.isInteger(idx) || idx < 0 || !Array.isArray(v)) continue;
    const set = new Set<string>();
    for (const f of v) if (isFlag(f)) set.add(f);
    if (set.size > 0) blockFlags.set(idx, set);
  }
  if (blockFlags.size === 0) return [];
  // maximal runs of adjacent flag blocks
  const sorted = [...blockFlags.keys()].sort((a, b) => a - b);
  const raw: { start: number; end: number }[] = [];
  let start = sorted[0];
  let prev = sorted[0];
  for (const b of sorted.slice(1)) {
    if (b === prev + 1) {
      prev = b;
    } else {
      raw.push({ start, end: prev });
      start = b;
      prev = b;
    }
  }
  raw.push({ start, end: prev });
  // left-to-right transitive merging: gap < min(lenA, lenB), len = span length (gaps included)
  const merged: { start: number; end: number }[] = [];
  for (const g of raw) {
    const last = merged[merged.length - 1];
    if (last) {
      const gap = g.start - last.end - 1;
      const lenA = last.end - last.start + 1;
      const lenB = g.end - g.start + 1;
      if (gap < Math.min(lenA, lenB)) {
        last.end = g.end; // merge; the merged group counts with its total span from now on
        continue;
      }
    }
    merged.push({ start: g.start, end: g.end });
  }
  return merged.map((g) => ({ start: g.start, end: g.end, winner: groupWinner(blockFlags, g.start, g.end) }));
}

// tint color (CSS) of a column/block covered by a group, else null (original bar color)
export function tintForBlock(groups: readonly FeatureGroup[], block: number): string | null {
  for (const g of groups) {
    if (block >= g.start && block <= g.end) return g.winner;
  }
  return null;
}

export function tintColor(winner: string): string {
  return `color-mix(in srgb, ${catalogColor(winner)} ${FEATURE_TINT_MIX_PCT}%, currentColor)`; // PLG-ANF-011: catalog color
}

// D-574: per-block tint info. Every single block with at least one flag is tinted (blocks
// without flags stay neutral, group spans/gap blocks are NOT tinted anymore). One flag ->
// solid color-mix tint (FEATURE_TINT_MIX_PCT); several flags -> a linear gradient over the
// flag colors in FEATURE_FLAG_PRIORITY order; the tooltip lists the flags of this block.
export interface BlockTintInfo {
  flags: string[]; // flags of the block in catalog priority order
  colors: string[]; // catalog color per flag (gradient stops, same order)
  tooltip: string; // comma-separated flag names of this block, e.g. "zaag, metal_wall"
}

export function blockTintInfo(flags: FlagMap | null | undefined, block: number): BlockTintInfo | null {
  if (!flags) return null;
  const raw = flags[String(block)];
  if (!Array.isArray(raw)) return null;
  const set = new Set<string>();
  for (const f of raw) if (isFlag(f)) set.add(f);
  if (set.size === 0) return null;
  const ordered = catalogPriority().filter((f) => set.has(f)); // PLG-ANF-011
  return { flags: ordered, colors: ordered.map((f) => catalogColor(f)), tooltip: ordered.join(", ") };
}

// D-574: merge the tint infos of several blocks covered by one aggregated column into one:
// the union of their flags in priority order (single color -> solid tint, several -> gradient)
export function mergeTintInfos(infos: readonly (BlockTintInfo | null)[]): BlockTintInfo | null {
  const set = new Set<string>();
  for (const info of infos) if (info) for (const f of info.flags) set.add(f);
  if (set.size === 0) return null;
  const ordered = catalogPriority().filter((f) => set.has(f)); // PLG-ANF-011
  return { flags: ordered, colors: ordered.map((f) => catalogColor(f)), tooltip: ordered.join(", ") };
}

// a layout column as needed for the icon geometry: pixel span plus the bar value (D-604:
// the icon must never vertically overflow the bars below it, so its side is limited by the
// MINIMUM bar height of the group, not by the whole block-area height)
export interface IconGeometryColumn {
  x: number;
  width: number;
  blockStart: number;
  blockEnd: number;
  value: readonly [number, number] | null; // per-channel-half bar heights in viewBox units 0..255 (null = no bar)
}

// D-604: minimum total bar height (hl + hr, viewBox units 0..50 per half) over all columns of
// the group that actually render a bar, converted to device px (hDev device px = 100 viewBox
// units). Columns without a value render no bar and are skipped; a group without any bar
// gets 0. hl/hr follow the render rule max(0.5, v*50/255).
export function groupMinBarHeightDevPx(
  group: FeatureGroup,
  columns: readonly IconGeometryColumn[],
  heightDevPx: number,
): number {
  const hDev = Math.max(1, Math.floor(heightDevPx) || 100);
  let minUnits = Infinity;
  for (const c of columns) {
    if (c.blockEnd <= group.start || c.blockStart > group.end) continue;
    if (c.value == null) continue;
    const hl = Math.max(0.5, (c.value[0] * 50) / 255);
    const hr = Math.max(0.5, (c.value[1] * 50) / 255);
    minUnits = Math.min(minUnits, hl + hr);
  }
  if (minUnits === Infinity) return 0;
  return (minUnits * hDev) / 100;
}

// geometry of one group's icon in viewBox units. columns come from computeWaveformLayout
// (x/width in device px = viewBox x units, the svg viewBox is "0 0 W_dev 100"); heightDevPx is
// the rendered svg height in device px (100 viewBox units map to heightDevPx px).
// D-604: icon side (device px) = min(group width, min bar height of the group - margin), so
// the icon never vertically overflows the underlying bars; groups whose bars are too low for
// the margin (side <= 0) render no icon.
export interface GroupIconGeometry {
  group: FeatureGroup;
  x: number; // viewBox x of the icon's top-left corner
  y: number; // viewBox y of the icon's top-left corner (icon center sits exactly on y = 50)
  size: number; // icon side length in viewBox units (square)
  widthPx: number; // total group width in device px
}

export function computeGroupIconGeometries(
  groups: readonly FeatureGroup[],
  columns: readonly IconGeometryColumn[],
  heightDevPx: number,
): GroupIconGeometry[] {
  const out: GroupIconGeometry[] = [];
  const h = Math.max(1, Math.floor(heightDevPx) || 100);
  for (const g of groups) {
    // pixel span of the group: first column overlapping [start, end] .. last one
    let x0: number | null = null;
    let x1 = 0;
    for (const c of columns) {
      if (c.blockEnd <= g.start || c.blockStart > g.end) continue;
      if (x0 === null) x0 = c.x;
      x1 = Math.max(x1, c.x + c.width);
    }
    if (x0 === null) continue;
    const widthPx = x1 - x0;
    if (widthPx < GROUP_ICON_MIN_PX) continue; // no icon below 24 device px total width
    // D-604: height limit from the group's lowest bar, not the whole block area
    const sizePx = Math.min(widthPx, groupMinBarHeightDevPx(g, columns, h) - GROUP_ICON_HEIGHT_MARGIN_PX);
    if (sizePx <= 0) continue; // bars too low for the margin -> no icon
    const size = (sizePx * 100) / h; // viewBox units (100 units = h device px)
    out.push({
      group: g,
      x: (x0 + x1) / 2 - size / 2, // horizontally centered in the group
      y: 50 - size / 2, // vertically centered exactly on the midline y = 50
      size,
      widthPx,
    });
  }
  return out;
}

// D-583: the same icon geometry in CSS PIXELS for an overlay svg whose viewBox is
// "0 0 cssWidth cssHeight" (1 unit = 1 css px on screen in BOTH axes). The bars svg uses
// preserveAspectRatio="none" with viewBox "0 0 W_dev 100", so its x and y units scale
// differently (1 x-unit = 1/dpr css px, 1 y-unit = cssHeight/100 css px) and an icon
// drawn there with a uniform scale is stretched unless cssHeight * dpr == 100. Rendered
// in the css-px overlay instead, a square icon (equal side in x and y units) is exactly
// square on screen. The >= GROUP_ICON_MIN_PX threshold and the height margin stay in
// DEVICE pixels, exactly as in computeGroupIconGeometries.
export interface GroupIconGeometryCss {
  group: FeatureGroup;
  x: number; // css px, top-left corner of the square icon
  y: number; // css px, top-left corner (icon center sits exactly on the vertical midline)
  size: number; // side length in css px (square)
  widthPx: number; // total group width in css px
}

export function computeGroupIconGeometriesCss(
  groups: readonly FeatureGroup[],
  columns: readonly IconGeometryColumn[],
  cssHeight: number,
  dpr: number,
): GroupIconGeometryCss[] {
  const ratio = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
  const hDev = Math.max(1, Math.floor(cssHeight * ratio) || 100); // block-area height in device px
  const hCss = Number.isFinite(cssHeight) && cssHeight > 0 ? cssHeight : hDev / ratio;
  const out: GroupIconGeometryCss[] = [];
  for (const g of groups) {
    let x0: number | null = null;
    let x1 = 0;
    for (const c of columns) {
      if (c.blockEnd <= g.start || c.blockStart > g.end) continue;
      if (x0 === null) x0 = c.x;
      x1 = Math.max(x1, c.x + c.width);
    }
    if (x0 === null) continue;
    const widthDev = x1 - x0;
    if (widthDev < GROUP_ICON_MIN_PX) continue; // no icon below 24 device px total width
    // D-604: height limit from the group's lowest bar (device px), not the whole block area
    const sizeDev = Math.min(widthDev, groupMinBarHeightDevPx(g, columns, hDev) - GROUP_ICON_HEIGHT_MARGIN_PX);
    if (sizeDev <= 0) continue; // bars too low for the margin -> no icon
    const size = sizeDev / ratio; // side length in css px
    out.push({
      group: g,
      x: (x0 + x1) / 2 / ratio - size / 2, // horizontally centered in the group
      y: hCss / 2 - size / 2, // vertically centered exactly on the midline
      size,
      widthPx: widthDev / ratio,
    });
  }
  return out;
}
