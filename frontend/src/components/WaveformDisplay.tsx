// D-541: shared waveform display - unifies the complete waveform rendering (bars plus the
// badge row Energy/Tonart/BPM) that used to live in QueueSongCard (WaveformBackground +
// inline badges) and SongDetailDialog. Used by both call sites with identical look; every
// data-testid of the previous markup is unchanged (bars: testId, badges: keyTestId /
// bpmTestId / energyTestId). D-566: the dBFS badge (D-543) is removed entirely.
// NOT part of this component (stay at the call sites): position,
// title, artist, position/duration, progress bar of the cards, the playhead marker and
// the complete marker (D-536).
//
// Waveform bars: subtle background over the whole container (inset-0, behind the text,
// low opacity). D-485: without data nothing is rendered at all (no placeholder); with
// data the upper half (y 0..50) shows the left channel, the lower half (50..100) the right
// channel, both over exactly the same columns. D-526: the geometry comes from
// computeWaveformLayout in DEVICE pixels - the svg viewBox is "0 0 W_dev 100", every
// column boundary is an integer device pixel. Both render paths (rects below
// WAVEFORM_SVG_NODE_BUDGET, one path per channel half above) use the same layout.
// Newly appearing bars grow in via the waveform-bar-in keyframe, unchanged bars do not
// re-animate (stable keys), and the height/y transition smooths growing bars between
// status polls. B9: bar keys are stable (segment/bar index only, no content hash), so a
// CHANGED value does not remount the bar - the 300 ms height/y transition morphs it
// softly from old to new; for the transition duration the changed bars additionally get
// the waveform-bar-highlight class (state-driven, ~300 ms). B1: live values are
// max-normalized like stored waves (pure display scaling). B2: while a recording is
// active (live) but no confirmed block has arrived yet, a pulsing placeholder strip is
// rendered instead of nothing.
//
// D-575: optional coverage circle (bottom right, same look as in the song detail dialog):
// coverage = 0..99 shows the number, done (100% or completed recording) shows a check
// mark on emerald, pulsing adds the coverage-pulse red shadow while the current song
// records. coverageDesktopOnly = true at the queue-card call sites (hidden md:flex, desktop
// only), false in the dialog (visible on all viewports). Replaces the former complete
// marker (D-536) on the cards.
import { memo, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";
import { computeWaveformLayout } from "../lib/waveformLayout";
import {
  buildFeatureGroups,
  computeGroupIconGeometriesCss,
  blockTintInfo,
  mergeTintInfos,
  FEATURE_TINT_MIX_PCT,
  type BlockTintInfo,
  type FeatureGroup,
} from "../lib/featureFlags";
import { FeatureIcon } from "./FeatureIcon";
import { camelotCode, camelotColor, tonalityTitle, type Tonality } from "../lib/tonality";
import { missingBlocks } from "../lib/coverage";

// D-504: SVG node budget per visible page - beyond 50,000 waveform bar nodes the bars
// switch to path rendering (one path per channel half, same look, same testids)
export const WAVEFORM_SVG_NODE_BUDGET = 50_000;

// D-542: fixed slot widths - key column exactly 3 characters (Camelot code max 3 chars,
// e.g. "12B"), BPM column exactly 7 characters ("200 BPM" is the maximum)
export const WAVEFORM_KEY_SLOT_CH = 3;
export const WAVEFORM_BPM_SLOT_CH = 7;
// D-566: fixed gap between the badge slots (energy, key column, BPM column) is 10px;
// every badge span is whitespace-nowrap and the badge row flex-nowrap, so no badge
// value ever wraps to a second line
export const WAVEFORM_BADGE_GAP_PX = 10;

// B9: bar keys are stable (index only) - a changed value morphs via the CSS height/y
// transition instead of remounting; no content hash in keys anymore.

export const WaveformDisplay = memo(function WaveformDisplay({
  values,
  totalBlocks,
  live = false,
  loading = false, // W1: batch for this track still fetching -> pulsing placeholder
  testId,
  tonality,
  bpm,
  energy,
  badgesDesktopOnly,
  pulse = false,
  keyTestId,
  bpmTestId,
  energyTestId,
  featureFlags,
  featuresVisible = true, // D-603: false hides ONLY the feature-group icon overlay (per-block tints/tooltips stay)
  highlightFeature = null, // D-606: legend hover - highlight all columns whose blocks carry this flag
  coverage,
  coverageDone = false,
  coveragePulsing = false,
  coverageTestId,
  coverageDesktopOnly = false,
  onExportWaveform,
  exportTestId,
}: {
  values: ([number, number] | null)[] | null | undefined;
  totalBlocks?: number; // D-533: total grid size ceil(durationMs/100) - fixed bar positions
  live?: boolean; // D-533: only the actively recording card renders individual rects (bar-in keyframes)
  loading?: boolean; // W1: data for this track not in cache yet -> pulsing placeholder instead of nothing
  testId: string; // data-testid of the bars element
  tonality: Tonality | null | undefined; // Camelot key badge (null -> no badge)
  bpm: number | null | undefined; // BPM badge (null -> no badge)
  energy?: number | null; // D-549: energy badge (null -> no badge), rendered before the tonality badge
  badgesDesktopOnly: boolean; // true -> badges hidden md:block (queue cards), false -> always visible (dialog)
  pulse: boolean; // D-544: badges of the current song pulse while recording (initial/full_revalidation)
  keyTestId: string;
  bpmTestId: string;
  energyTestId: string; // D-549
  featureFlags?: Record<string, string[]> | null; // D-572: per-block song-feature flags (null = no flag data)
  featuresVisible?: boolean; // D-603: false -> the feature-group icon overlay scales to 0 (per-block tints/tooltips stay visible)
  highlightFeature?: string | null; // D-606: flag name hovered in the song detail legend (null -> no highlight)
  coverage?: number; // D-575: coverage in percent 0..100 (undefined -> no circle)
  coverageDone?: boolean; // D-575: 100% or completed -> check mark, emerald, no pulse
  coveragePulsing?: boolean; // D-575: red shadow pulse while the current song records
  coverageTestId?: string; // D-575: data-testid of the circle (undefined -> no circle)
  coverageDesktopOnly?: boolean; // D-575: true on the cards (hidden md:flex), false in the dialog (all viewports)
  onExportWaveform?: () => void; // D-584: export handler - button rendered only when set (call sites set it only when waveform data exists)
  exportTestId?: string; // D-584: data-testid of the export button (rendered only together with onExportWaveform)
}) {
  const hasValues = values != null && values.length > 0;
  // B9: block indices whose value changed since the last snapshot - those bars get the
  // waveform-bar-highlight class for the 300 ms transition duration
  const prevValuesRef = useRef<typeof values>(null);
  const [changingBlocks, setChangingBlocks] = useState<ReadonlySet<number>>(new Set());
  useEffect(() => {
    const prev = prevValuesRef.current;
    prevValuesRef.current = values;
    if (!prev || !values) return undefined;
    const changed = new Set<number>();
    const n = Math.max(prev.length, values.length);
    for (let i = 0; i < n; i++) {
      const a = prev[i] ?? null;
      const b = values[i] ?? null;
      if ((a?.[0] ?? null) !== (b?.[0] ?? null) || (a?.[1] ?? null) !== (b?.[1] ?? null)) changed.add(i);
    }
    if (changed.size === 0) return undefined;
    setChangingBlocks(changed);
    const t = setTimeout(() => setChangingBlocks(new Set()), 320); // matches the 300 ms bar transition
    return () => clearTimeout(t);
  }, [values]);
  const spanRef = useRef<HTMLSpanElement>(null);
  // D-526: measured container size in CSS pixels + the current devicePixelRatio;
  // ResizeObserver per instance + matchMedia for dpr changes, recompute on rAF
  // D-572: cssHeight is measured too - the feature icons size against the block-area height in device px
  const [size, setSize] = useState<{ cssWidth: number; cssHeight: number; dpr: number }>({ cssWidth: 0, cssHeight: 0, dpr: 1 });
  useLayoutEffect(() => {
    if (!hasValues) return undefined;
    const el = spanRef.current;
    if (!el) return undefined;
    let raf = 0;
    const update = () => {
      const cssWidth = el.clientWidth;
      const cssHeight = el.clientHeight;
      const dpr = window.devicePixelRatio || 1;
      setSize((prev) => (prev.cssWidth === cssWidth && prev.cssHeight === cssHeight && prev.dpr === dpr ? prev : { cssWidth, cssHeight, dpr }));
    };
    update(); // synchronous first measurement (before paint)
    const ro = new ResizeObserver(() => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(update);
    });
    ro.observe(el);
    const mq = window.matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`);
    const onDprChange = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(update);
    };
    mq.addEventListener("change", onDprChange);
    return () => {
      ro.disconnect();
      mq.removeEventListener("change", onDprChange);
      cancelAnimationFrame(raf);
    };
  }, [hasValues]);
  const layout = useMemo(
    () => (values && size.cssWidth > 0 ? computeWaveformLayout(size.cssWidth, size.dpr, values, totalBlocks) : null),
    [values, size, totalBlocks],
  );
  // D-461/D-485: values are 0..255, each half is 50 high - map to 0..50
  // (h = max(0.5, v*50/255)); top half anchored at the midline growing up
  // (y = 50 - h), bottom half anchored at the midline growing down (y = 50)
  const cols = layout ? layout.columns : [];
  // D-572: feature groups from the per-block flags (null = no flag data -> no groups).
  // D-583: icon geometry in CSS PIXELS (computeGroupIconGeometriesCss) - the icons render
  // in a separate overlay svg whose viewBox is "0 0 cssWidth cssHeight", so 1 unit = 1 px
  // in both axes and every icon stays exactly square; the bars svg below uses
  // preserveAspectRatio="none" (viewBox "0 0 W_dev 100") and would stretch them otherwise.
  // side = min(group width, block-area height - 3) in device px, rendered only at
  // >= GROUP_ICON_MIN_PX total device-px width, centered on the vertical midline
  const featureGroups: FeatureGroup[] = useMemo(() => buildFeatureGroups(featureFlags), [featureFlags]);
  const iconGeos = useMemo(() => {
    if (!layout || featureGroups.length === 0 || size.cssHeight <= 0) return [];
    return computeGroupIconGeometriesCss(featureGroups, cols, size.cssHeight, size.dpr);
  }, [featureGroups, cols, layout, size]);
  // D-574: per-block tint - every single flagged block tints its column (unflagged blocks and
  // group gap blocks stay neutral). A column aggregates its covered blocks' flags (union in
  // priority order): one flag -> solid color-mix tint, several flags -> linear gradient.
  const colTint = useMemo(() => {
    const m = new Map<number, BlockTintInfo>();
    if (!featureFlags) return m;
    for (const col of cols) {
      const infos: (BlockTintInfo | null)[] = [];
      for (let b = col.blockStart; b < col.blockEnd; b++) infos.push(blockTintInfo(featureFlags, b));
      const merged = mergeTintInfos(infos);
      if (merged) m.set(col.x, merged);
    }
    return m;
  }, [featureFlags, cols]);
  // D-606: columns whose covered blocks carry the hovered legend flag get the highlight
  // (scaleY 1.12 from the midline + brightness, 150 ms ease, both render paths); the map is
  // keyed by column x and also feeds the path-segment merge key so highlighted and
  // neutral runs never merge into one segment
  const colHighlight = useMemo(() => {
    const m = new Set<number>();
    if (!highlightFeature || !featureFlags) return m;
    for (const col of cols) {
      for (let b = col.blockStart; b < col.blockEnd; b++) {
        const info = blockTintInfo(featureFlags, b);
        if (info && info.flags.includes(highlightFeature as never)) {
          m.add(col.x);
          break;
        }
      }
    }
    return m;
  }, [highlightFeature, featureFlags, cols]);
  // D-574: stable svg gradient ids for the multi-flag columns (linearGradient per column,
  // horizontal over the flag colors in priority order)
  const gid = useId().replace(/[^a-zA-Z0-9]/g, "");
  const gradId = (x: number) => `${gid}-wfg-${x}`;
  const colFill = (x: number): string => {
    const info = colTint.get(x);
    if (!info) return "currentColor";
    if (info.colors.length === 1) return `color-mix(in srgb, ${info.colors[0]} ${FEATURE_TINT_MIX_PCT}%, currentColor)`;
    return `url(#${gradId(x)})`;
  };
  const gradients = useMemo(() => {
    const defs: { id: string; colors: string[] }[] = [];
    for (const [x, info] of colTint) if (info.colors.length > 1) defs.push({ id: gradId(x), colors: info.colors });
    return defs;
  }, [colTint, gid]);
  // D-533 (render performance): one path string per channel half, computed once per
  // layout (memoized) - static cards render exactly these two paths, the live recording
  // card renders individual rects so each new bar can run the waveform-bar-in keyframe.
  // D-574: in path mode the bars are split into tint runs (flagged columns keep their own
  // segment with fill = color-mix/gradient url and a tooltip), so tinted and neutral
  // segments coexist; segments merge only when fill AND tooltip are identical
  const pathDs = useMemo(() => {
    // D-606 + B9: hl (highlight) participates in the merge key - highlighted and neutral runs
    // never merge into one segment, so the highlight class applies exactly to flagged columns;
    // B9: segments covering a changed block (changingBlocks) are highlighted for the
    // transition duration, keys stay stable (index only, no content hash)
    interface Seg {
      d: string;
      fill: string;
      tooltip: string | null;
      hl: boolean;
      b0: number;
      b1: number;
    }
    const segs: { top: Seg[]; bottom: Seg[] } = { top: [], bottom: [] };
    const changing = (b0: number, b1: number) => {
      for (let b = b0; b < b1; b++) if (changingBlocks.has(b)) return true;
      return false;
    };
    const push = (arr: Seg[], d: string, fill: string, tooltip: string | null, hl: boolean, b0: number, b1: number) => {
      const last = arr[arr.length - 1];
      if (last && last.fill === fill && last.tooltip === tooltip && last.hl === hl) {
        last.d += d;
        last.b1 = b1;
      } else arr.push({ d, fill, tooltip, hl, b0, b1 });
    };
    for (const col of cols) {
      const v = col.value;
      if (v === null) continue; // D-481: no column rendered
      const hl = Math.max(0.5, (v[0] * 50) / 255);
      const hr = Math.max(0.5, (v[1] * 50) / 255);
      const x0 = col.x;
      const x1 = col.x + col.width; // bar spans [x0, x1)
      const fill = colFill(x0);
      const tooltip = colTint.get(x0)?.tooltip ?? null;
      // B9: legend-hover highlight OR changed-block highlight for the transition window
      const hot = colHighlight.has(x0) || changing(col.blockStart, col.blockEnd);
      push(segs.top, `M${x0} 50L${x0} ${50 - hl}L${x1} ${50 - hl}L${x1} 50Z`, fill, tooltip, hot, col.blockStart, col.blockEnd);
      push(segs.bottom, `M${x0} 50L${x0} ${50 + hr}L${x1} ${50 + hr}L${x1} 50Z`, fill, tooltip, hot, col.blockStart, col.blockEnd);
    }
    return segs;
  }, [cols, colTint, colHighlight, gid, changingBlocks]);
  const visCls = badgesDesktopOnly ? "hidden md:block" : "";
  const energyVisible = energy != null;
  const showBadges = tonality != null || bpm != null || energyVisible;
  const showCoverage = coverageTestId != null && coverage != null;
  // D-584: hover title of the coverage circle lists the still missing blocks
  // (expected raster minus present blocks of the effectively stored wave)
  const coverageMissing = showCoverage ? missingBlocks(totalBlocks ?? null, values) : 0;
  const coverageTitle = coverageDone
    ? "Coverage 100 % – vollständig"
    : coverageMissing === 1
      ? `Coverage ${coverage} % – 1 Block fehlt`
      : `Coverage ${coverage} % – ${coverageMissing} Blöcke fehlen`;
  const showExport = onExportWaveform != null && exportTestId != null;
  // D-485: no data -> render nothing; B2 exception: while a recording is active (live)
  // but no confirmed block has arrived yet, a pulsing placeholder strip is rendered;
  // W1 exception: while the track's batch is still loading, a pulsing placeholder strip
  if (!hasValues && !showBadges && !showCoverage && !live && !loading) return null;
  return (
    <>
      {hasValues && (
        <WaveformBars
          spanRef={spanRef}
          testId={testId}
          live={live}
          values={values!}
          layout={layout}
          cols={cols}
          pathDs={pathDs}
          colTint={colTint}
          colFill={colFill}
          colHighlight={colHighlight}
          gradients={gradients}
          changingBlocks={changingBlocks}
          nodeBudget={values!.length * 2 > WAVEFORM_SVG_NODE_BUDGET}
        />
      )}
      {/* B2: recording placeholder - pulsing empty blocks while the live wave is still empty */}
      {live && !hasValues && (
        <span
          aria-hidden="true"
          data-testid={testId}
          className="waveform-active waveform-recording-placeholder pointer-events-none absolute inset-0 z-0 text-neutral-500"
        />
      )}
      {/* W1: loading placeholder - pulsing strip while this track's waveform batch is
          still fetching (per card, no global progress bar) */}
      {loading && !hasValues && !live && (
        <span
          aria-hidden="true"
          data-testid={`${testId}-loading`}
          className="waveform-loading-placeholder pointer-events-none absolute inset-0 z-0 text-neutral-500"
        />
      )}
      {/* D-583 (A2): feature-group icons in their own overlay svg with a CSS-pixel viewBox
          ("0 0 cssWidth cssHeight", preserveAspectRatio="none" is distortion-free here
          because the viewBox aspect equals the element aspect) - 1 unit = 1 css px in both
          axes, so every FeatureIcon stays exactly square no matter how the bars svg below
          stretches; rendered after the bars (same z-0, later in DOM -> above bars, below
          the z-10 badges), in BOTH render paths (rects and path), pointer-events-none.
          Same testids as before: {testId}-flag-<winner> */}
      {/* D-603: the overlay stays mounted while hidden so the scale transition runs;
          featuresVisible=false scales it to 0 (150 ms ease-in-out) - only the group
          icons hide, the per-block tints/tooltips of the bars stay untouched */}
      {hasValues && iconGeos.length > 0 && size.cssWidth > 0 && size.cssHeight > 0 && (
        <span
          aria-hidden="true"
          data-testid={`${testId}-feature-overlay`}
          className={`pointer-events-none absolute inset-0 z-0 origin-center transition-transform duration-150 ease-in-out ${featuresVisible ? "scale-100" : "scale-0"}`}
        >
          <svg viewBox={`0 0 ${size.cssWidth} ${size.cssHeight}`} preserveAspectRatio="none" className="h-full w-full">
            {iconGeos.map((geo) => (
              <FeatureIcon
                key={`${geo.group.start}-${geo.group.end}`}
                flag={geo.group.winner}
                x={geo.x}
                y={geo.y}
                size={geo.size}
                testId={`${testId}-flag-${geo.group.winner}`}
              />
            ))}
          </svg>
        </span>
      )}
      {/* D-541/D-542 + D-566: badge row Energy/Tonart/BPM - a right-anchored, absolutely
          positioned flex row with fixed-width slots and the fixed WAVEFORM_BADGE_GAP_PX
          (10px) gap between the slots; the row is flex-nowrap and every badge span
          whitespace-nowrap, so no badge value wraps. D-549: the energy badge sits before
          the key column. D-576 (aendert D-523): the row sits at the TOP (top-1 right-1) -
          the top offset equals the right offset (4px each), no -translate-y-1/2 anymore.
          Anchor invariant: the right edges of the key column and the BPM column never
          move, whatever the values are. Each badge renders only when its value is
          non-null; cards desktop-only (hidden md:flex), dialog always visible. All
          badges use text-xs font-semibold. */}
      {showBadges && (
        <span
          className={`absolute right-1 top-1 z-10 flex flex-nowrap items-center ${badgesDesktopOnly ? "hidden md:flex" : ""}`}
          style={{ gap: `${WAVEFORM_BADGE_GAP_PX}px` }}
        >
          {energyVisible && (
            // D-549: energy badge - lightning emoji U+26A1, one space, then the integer score
            // D-604: waveform-text-shadow on every text above the waveform
            <span data-testid={energyTestId} className={`waveform-text-shadow whitespace-nowrap text-xs font-semibold text-amber-300 ${visCls}`} title="Energie-Score (0–100)">
              <span className={pulse ? "waveform-badge-pulse" : undefined}>⚡ {energy}</span>
            </span>
          )}
          {tonality != null && (
            // D-542: fixed 3-char column, text centered like a table column - one- and
            // two-digit Camelot codes sit on the same vertical midline
            <span
              data-testid={keyTestId}
              className={`waveform-text-shadow min-w-0 whitespace-nowrap text-center text-xs font-semibold ${visCls}`}
              style={{ color: camelotColor(tonality), width: `${WAVEFORM_KEY_SLOT_CH}ch`, minWidth: 0, flex: "none" }}
              title={tonalityTitle(tonality)}
            >
              <span className={pulse ? "waveform-badge-pulse" : undefined}>{camelotCode(tonality)}</span>
            </span>
          )}
          {bpm != null && (
            // D-542: fixed 7-char column ("200 BPM" max)
            <span data-testid={bpmTestId} className={`waveform-text-shadow min-w-0 whitespace-nowrap text-xs font-semibold text-neutral-400 ${visCls}`} style={{ width: `${WAVEFORM_BPM_SLOT_CH}ch`, minWidth: 0, flex: "none" }}>
              <span className={pulse ? "waveform-badge-pulse" : undefined}>{Math.round(bpm)} BPM</span>
            </span>
          )}
        </span>
      )}
      {/* D-575: coverage circle, bottom right - the number is the coverage in % (0..99),
          at 100% (or a completed recording) a check mark instead, never a "%" sign; while
          the current song records in an active mode a red shadow pulses from the circle
          edge, at 100%/completed the circle is emerald without a shadow. Cards render it
          desktop-only (hidden md:flex), the dialog on all viewports. Replaces the former
          complete marker (D-536) on the cards. */}
      {showCoverage && (
        <span
          data-testid={coverageTestId}
          // D-584: hover shows the number of still missing blocks (or "vollständig" at 100%)
          title={coverageTitle}
          // D-604: z-20 above the z-10 card text (hover/click win), cursor-default on the
          // text, subtle text shadow; the title sits on the span itself so the tooltip
          // also fires when the pointer is over the text
          className={`waveform-text-shadow absolute bottom-1 right-1 z-20 flex h-6 w-6 cursor-default items-center justify-center rounded-full text-[10px] font-semibold ${
            coverageDesktopOnly ? "hidden md:flex" : ""
          } ${coverageDone ? "bg-emerald-600 text-emerald-50" : "bg-neutral-800/80 text-neutral-200"} ${coveragePulsing ? "coverage-pulse" : ""}`}
        >
          {coverageDone ? "✓" : coverage}
        </span>
      )}
      {/* D-584: export button directly left of the coverage circle - same size (h-6 w-6),
          same positioning logic (bottom-1, right-8 so it sits right next to the circle at
          right-1), same desktop-only rule as the coverage circle (hidden md:flex on the
          cards, all viewports in the dialog); rendered only when the call site provides a
          handler (i.e. waveform data exists) */}
      {showExport && (
        <button
          type="button"
          data-testid={exportTestId}
          title="Waveform als JSON exportieren"
          aria-label="Waveform als JSON exportieren"
          onClick={onExportWaveform}
          // D-604: z-20 above the z-10 card text (hover/click win), cursor-default on the
          // icon text, subtle text shadow; title on the button itself
          className={`waveform-text-shadow absolute bottom-1 right-8 z-20 flex h-6 w-6 cursor-default items-center justify-center rounded-full bg-neutral-800/80 text-[10px] text-neutral-200 hover:bg-neutral-700 ${coverageDesktopOnly ? "hidden md:flex" : ""}`}
        >
          ⬇
        </button>
      )}
    </>
  );
});

// the bars element itself (two render paths, D-504/D-526/D-533); split out so the
// display component stays readable - pure presentational, no own state
function WaveformBars({
  spanRef,
  testId,
  live,
  values,
  layout,
  cols,
  pathDs,
  colTint,
  colFill,
  colHighlight,
  gradients,
  changingBlocks,
  nodeBudget,
}: {
  spanRef: RefObject<HTMLSpanElement | null>;
  testId: string;
  live: boolean;
  values: ([number, number] | null)[];
  layout: ReturnType<typeof computeWaveformLayout> | null;
  cols: ReturnType<typeof computeWaveformLayout>["columns"];
  pathDs: { top: { d: string; fill: string; tooltip: string | null; hl: boolean; b0: number; b1: number }[]; bottom: { d: string; fill: string; tooltip: string | null; hl: boolean; b0: number; b1: number }[] };
  colTint: Map<number, BlockTintInfo>; // D-574: column x -> merged per-block tint info (tooltip = flags of the covered blocks)
  colFill: (x: number) => string; // D-574: column x -> fill (currentColor | color-mix | gradient url)
  colHighlight: Set<number>; // D-606: column x values highlighted via the legend hover
  gradients: { id: string; colors: string[] }[]; // D-574: linearGradient defs for multi-flag columns
  changingBlocks: ReadonlySet<number>; // B9: block indices changed in the last snapshot - highlighted for the transition
  nodeBudget: boolean;
}) {
  // D-583: the feature-group icons are NOT rendered here anymore - they live in the
  // square-preserving css-px overlay svg of the parent component (rendered once for both
  // render paths, above the bars, below the z-10 badges)
  // D-574: one linearGradient per multi-flag column, horizontal over the flag colors in
  // priority order; rendered in both render paths
  const defs = (
    <defs>
      {gradients.map((g) => (
        <linearGradient key={g.id} id={g.id} x1="0" y1="0" x2="1" y2="0">
          {g.colors.map((c, i) => (
            <stop key={`${c}-${i}`} offset={`${(i / (g.colors.length - 1)) * 100}%`} stopColor={c} />
          ))}
        </linearGradient>
      ))}
    </defs>
  );
  // D-574: hover tooltip via <title> on the flagged element; the bars span is
  // pointer-events-none, so only flagged segments re-enable pointer events to receive hover
  // B9: the key is stable (segment index only, no content hash) - a changed segment does
  // not remount, the 300 ms height/y transition morphs it softly; the highlight class for
  // changed blocks is carried by s.hl (computed in pathDs from changingBlocks)
  const segPath = (s: { d: string; fill: string; tooltip: string | null; hl: boolean }, cls: string, key: string) => (
    <path
      key={key}
      className={s.hl ? `${cls} waveform-bar-highlight` : cls}
      shapeRendering="crispEdges"
      d={s.d}
      fill={s.fill}
      style={s.tooltip ? { pointerEvents: "auto" } : undefined}
    >
      {s.tooltip ? <title>{s.tooltip}</title> : null}
    </path>
  );
  // D-533: static cards (no active recording) always render the memoized path pair;
  // the live card renders rects, falling back to the same path geometry beyond the node
  // budget (D-504/D-526: identical device-pixel geometry in both render paths)
  if (!live || nodeBudget) {
    return (
      <span
        ref={spanRef}
        aria-hidden="true"
        data-testid={testId}
        // D-520: contrast raised from opacity-25 to opacity-50 (40..60%) so the wave is
        // clearly visible in every design; still z-0 behind the text, text colors unchanged
        className="waveform-active pointer-events-none absolute inset-0 z-0 text-neutral-500 opacity-50"
      >
        {layout && (
        <svg viewBox={`0 0 ${layout.viewBoxWidth} 100`} preserveAspectRatio="none" className="h-full w-full">
          {defs}
          {pathDs.top.map((s, i) => segPath(s, "waveform-bar waveform-bar-top", `t${i}`))}
          {pathDs.bottom.map((s, i) => segPath(s, "waveform-bar waveform-bar-bottom", `b${i}`))}
        </svg>
        )}
      </span>
    );
  }
  return (
    <span
      ref={spanRef}
      aria-hidden="true"
      data-testid={testId}
      // D-520: opacity-50 (40..60%) - clearly visible in every design, still behind the text
      className="waveform-active pointer-events-none absolute inset-0 z-0 text-neutral-500 opacity-50"
    >
      {layout && (
      <svg viewBox={`0 0 ${layout.viewBoxWidth} 100`} preserveAspectRatio="none" className="h-full w-full">
        {defs}
        {cols.map((col) => {
          const v = col.value;
          if (v === null) return null; // D-481: no bar for an all-null column
          const hl = Math.max(0.5, (v[0] * 50) / 255);
          const hr = Math.max(0.5, (v[1] * 50) / 255);
          const fill = colFill(col.x); // D-574: per-block tint (color-mix or gradient) or neutral currentColor
          const tooltip = colTint.get(col.x)?.tooltip ?? null;
          // B9: stable key (column x only, no content hash) - a changed value morphs via
          // the 300 ms height/y transition instead of remounting; blocks changed in the
          // last snapshot additionally get waveform-bar-highlight for the transition window
          let changed = false;
          for (let b = col.blockStart; b < col.blockEnd; b++) if (changingBlocks.has(b)) { changed = true; break; }
          const hot = colHighlight.has(col.x) || changed;
          return (
            <g key={col.x} style={tooltip ? { pointerEvents: "auto" } : undefined}>
              {/* D-574: hover tooltip lists the flags of this block; only flagged bars get pointer events */}
              {tooltip ? <title>{tooltip}</title> : null}
              {/* D-526: bar spans [col.x, col.x + col.width) in device pixels;
                  D-606 + B9: highlighted columns get waveform-bar-highlight on both rects */}
              <rect className={`waveform-bar waveform-bar-top${hot ? " waveform-bar-highlight" : ""}`} shapeRendering="crispEdges" x={col.x} y={50 - hl} width={col.width} height={hl} fill={fill} />
              <rect className={`waveform-bar waveform-bar-bottom${hot ? " waveform-bar-highlight" : ""}`} shapeRendering="crispEdges" x={col.x} y={50} width={col.width} height={hr} fill={fill} />
            </g>
          );
        })}
      </svg>
      )}
    </span>
  );
}
