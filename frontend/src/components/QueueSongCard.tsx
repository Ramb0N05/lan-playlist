// E6: shared queue-song card (D-429 markup) used by the public queue (PublicHome)
// and by "Meine Songs" (UserView) - identical look: position, 48x48 cover, three
// text lines (title / artist / duration \u00b7 optional trailing; D-463: no add timestamp),
// current-song highlight with progress fill and the 300 ms queue-wipe-in/out animation.
import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { formatDuration } from "./ui";
import { camelotCode, camelotColor, tonalityTitle, type Tonality } from "../lib/tonality";
import { computeWaveformLayout } from "../lib/waveformLayout";

// D-504: SVG node budget per visible page - beyond 50,000 waveform bar nodes the bars
// switch to path rendering (one path per channel half, same look, same testids)
export const WAVEFORM_SVG_NODE_BUDGET = 50_000;

// Subtle waveform as a background over the whole card area (inset-0, behind the text,
// low opacity - readability of the text is preserved). D-485: without data nothing
// is rendered at all (no placeholder - the card looks exactly like mode "off"); with data
// the upper card half (y 0..50) shows the left channel, the lower half (50..100) the
// right channel, both over exactly the same columns (synchronized, no offset).
// D-526: the geometry comes from computeWaveformLayout in DEVICE pixels - the svg viewBox
// is "0 0 W_dev 100" (1 unit = 1 device pixel), every column boundary is an integer
// device pixel and the gap behind each bar is exactly 1 device pixel (1/dpr CSS px)
// at every card width, block count and zoom; blocks finer than 2 device pixels are
// aggregated per column by maximum. Both render paths (rects below
// WAVEFORM_SVG_NODE_BUDGET, one path per channel half above) use the same layout.
// Newly appearing bars grow in via the waveform-bar-in keyframe, bars with an
// unchanged value do not re-animate (stable keys), and the height/y transition
// smooths growing bars between status polls.
export const WaveformBackground = memo(function WaveformBackground({
  buckets,
  testId,
  totalBlocks,
  live = false,
}: {
  buckets?: ([number, number] | null)[] | null;
  testId: string;
  totalBlocks?: number; // D-533: total grid size ceil(durationMs/100) - fixed bar positions
  live?: boolean; // D-533: only the actively recording card renders individual rects (bar-in keyframes)
}) {
  const values = buckets && buckets.length ? buckets : null;
  const hasValues = values !== null;
  const spanRef = useRef<HTMLSpanElement>(null);
  // D-526: measured container size in CSS pixels + the current devicePixelRatio;
  // ResizeObserver per instance + matchMedia for dpr changes, recompute on rAF
  const [size, setSize] = useState<{ cssWidth: number; dpr: number }>({ cssWidth: 0, dpr: 1 });
  useLayoutEffect(() => {
    if (!hasValues) return undefined;
    const el = spanRef.current;
    if (!el) return undefined;
    let raf = 0;
    const update = () => {
      const cssWidth = el.clientWidth;
      const dpr = window.devicePixelRatio || 1;
      setSize((prev) => (prev.cssWidth === cssWidth && prev.dpr === dpr ? prev : { cssWidth, dpr }));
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
  // D-533 (render performance): one path string per channel half, computed once per
  // layout (memoized) - static cards render exactly these two paths, the live recording
  // card renders individual rects so each new bar can run the waveform-bar-in keyframe
  const pathDs = useMemo(() => {
    let topD = "";
    let bottomD = "";
    for (const col of cols) {
      const v = col.value;
      if (v === null) continue; // D-481: no column rendered
      const hl = Math.max(0.5, (v[0] * 50) / 255);
      const hr = Math.max(0.5, (v[1] * 50) / 255);
      const x0 = col.x;
      const x1 = col.x + col.width; // bar spans [x0, x1); 1 device pixel gap behind
      topD += `M${x0} 50L${x0} ${50 - hl}L${x1} ${50 - hl}L${x1} 50Z`;
      bottomD += `M${x0} 50L${x0} ${50 + hr}L${x1} ${50 + hr}L${x1} 50Z`;
    }
    return { topD, bottomD };
  }, [cols]);
  if (!values) return null; // D-485: no data -> no placeholder, render nothing
  // D-533: static cards (no active recording) always render the memoized path pair;
  // the live card renders rects, falling back to the same path geometry beyond the node
  // budget (D-504/D-526: identical device-pixel geometry in both render paths)
  if (!live || values.length * 2 > WAVEFORM_SVG_NODE_BUDGET) {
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
          <path className="waveform-bar waveform-bar-top" shapeRendering="crispEdges" d={pathDs.topD} fill="currentColor" />
          <path className="waveform-bar waveform-bar-bottom" shapeRendering="crispEdges" d={pathDs.bottomD} fill="currentColor" />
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
        {cols.map((col) => {
          const v = col.value;
          if (v === null) return null; // D-481: no bar for an all-null column
          const hl = Math.max(0.5, (v[0] * 50) / 255);
          const hr = Math.max(0.5, (v[1] * 50) / 255);
          return (
            <g key={col.x}>
              {/* D-526: bar spans [col.x, col.x + col.width] in device pixels, gap behind = 1 device pixel */}
              <rect className="waveform-bar waveform-bar-top" shapeRendering="crispEdges" x={col.x} y={50 - hl} width={col.width} height={hl} fill="currentColor" />
              <rect className="waveform-bar waveform-bar-bottom" shapeRendering="crispEdges" x={col.x} y={50} width={col.width} height={hr} fill="currentColor" />
            </g>
          );
        })}
      </svg>
      )}
    </span>
  );
});

export interface QueueSongItem {
  position: number;
  title: string;
  artist: string;
  duration_ms: number;
  added_at?: string | null;
  cover_url?: string | null;
  song_id?: number | null;
  spotify_track_id?: string | null; // D-446: for the Spotify link in the detail dialog
  added_by?: string | null; // D-446: user line in the detail dialog
  privileged?: boolean; // D-446: privileged badge in the detail dialog
}

export interface QueueSongTestIds {
  row: string;
  cover: string;
  progress: string;
  bar: string;
}

// Tracks the previous current row's fill bar so it can wipe out for 300 ms after a
// song change (queue-wipe-out); shared by both pages via the same logic as before.
// D-478: the exiting-bar cleanup lives in its own effect keyed only on exitingBar -
// the tracking effect below re-runs on every rAF progress frame, and its cleanup would
// otherwise cancel the 300 ms reset before it fires (stuck bar after a change to an
// unknown song). The previous position's bar is captured before lastBarRef is
// overwritten, so the wipe-out works for known AND unknown song changes alike.
export function useQueueWipe<T extends { position: number; song_id?: number | null; duration_ms: number }>(
  items: T[] | undefined,
  currentSongId: number | null | undefined,
  progressMs: number,
) {
  const currentPos = items?.find((q) => currentSongId != null && q.song_id === currentSongId)?.position ?? null;
  const [exitingBar, setExitingBar] = useState<{ position: number; widthPct: number } | null>(null);
  const lastBarRef = useRef<{ position: number; widthPct: number } | null>(null);
  const prevPosRef = useRef<number | null>(null);
  useEffect(() => {
    const prev = prevPosRef.current;
    prevPosRef.current = currentPos;
    if (prev !== null && prev !== currentPos) {
      // capture the previous row's bar before lastBarRef moves to the new position
      // (for an unknown song currentPos is null and lastBarRef still holds the old bar)
      const last = lastBarRef.current;
      if (last && last.position === prev) setExitingBar(last);
    }
    if (currentPos !== null) {
      const q = items?.find((i) => i.position === currentPos);
      if (q) {
        lastBarRef.current = {
          position: currentPos,
          widthPct: q.duration_ms > 0 ? Math.min(100, (progressMs / q.duration_ms) * 100) : 0,
        };
      }
    }
    return undefined;
  }, [currentPos, progressMs, items]);
  // wipe-out lifetime: exactly the 300 ms of the queue-wipe-out animation, independent
  // of the per-frame progress updates above
  useEffect(() => {
    if (exitingBar === null) return undefined;
    const id = setTimeout(() => setExitingBar(null), 300); // matches queue-wipe-out duration
    return () => clearTimeout(id);
  }, [exitingBar]);
  return { currentPos, exitingBar };
}

export const QueueSongCard = memo(function QueueSongCard({
  item,
  isCurrent,
  progressMs,
  wipeOutWidthPct,
  trailing,
  actions,
  testIds,
  onCoverClick,
  waveform,
  waveformTotalBlocks,
  waveformLive = false,
  showWaveform = true,
  waveformBpm,
  waveformKey,
  waveformComplete = false,
}: {
  item: QueueSongItem;
  isCurrent: boolean;
  progressMs: number; // displayed (interpolated) position of the current song
  wipeOutWidthPct: number | null; // width of the exiting bar copy when this row was the previous current
  trailing?: ReactNode; // line 3 after the timestamp (user / privileged badge on the public queue)
  actions?: ReactNode; // optional action area at the end of the row (e.g. Entfernen)
  testIds: QueueSongTestIds;
  onCoverClick?: (item: QueueSongItem) => void; // D-446: cover opens the song detail dialog (public home only)
  waveform?: ([number, number] | null)[] | null; // D-453/D-504: stereo values per 100 ms block for the background waveform (null -> nothing rendered)
  waveformTotalBlocks?: number; // D-533: total grid ceil(durationMs/100) - fixed bar positions from the left
  waveformLive?: boolean; // D-533: true only for the actively recording current card (rect render path)
  showWaveform?: boolean; // D-470: false in mode "off" - no waveform is rendered at all
  waveformBpm?: number | null; // D-499: daemon mode - BPM at the right end of the waveform, desktop only
  waveformKey?: Tonality | null; // D-515: daemon mode - Camelot key badge before the BPM badge, desktop only
  waveformComplete?: boolean; // D-536: daemon mode - complete marker (coverage == 1.0); a running recording never shows it
}) {
  const qProgress = isCurrent && item.duration_ms > 0 ? Math.min(100, (progressMs / item.duration_ms) * 100) : 0;
  return (
    <li
      data-testid={testIds.row}
      // B6: every queue row is its own card; E8: no border (aendert D-429), the position
      // span gets a fixed width (room for three-digit positions) so the rest never shifts
      className={`relative flex h-[72px] items-center gap-1 overflow-hidden rounded-lg px-2 py-1 ${
        isCurrent ? "font-semibold text-emerald-300" : ""
      }`}
    >
      {/* D-453: waveform as a dezent background over the whole card, behind all content;
          D-470: in mode "off" nothing waveform-related is rendered at all; D-485:
          without data the component renders nothing (no placeholder) */}
      {showWaveform && (
        <WaveformBackground buckets={waveform} testId={`${testIds.row}-waveform`} totalBlocks={waveformTotalBlocks} live={waveformLive} />
      )}
      {/* D-515: Camelot key badge (own color per tonality) BEFORE the BPM badge, desktop only */}
      {showWaveform && waveformKey != null && (
        // D-523: the Y centering comes ONLY from the inline transform (-50%) - Tailwind
        // v4's -translate-y-1/2 sets the CSS `translate` property, which would ADD a
        // second -50% Y shift on top of the inline transform and sit one badge height
        // too high; the horizontal calc(-100% - 52px) stays in the inline transform
        <span
          data-testid={`${testIds.row}-waveform-key`}
          className="absolute right-1 top-1/2 z-10 hidden md:block"
          style={{ color: camelotColor(waveformKey), transform: "translate(calc(-100% - 52px), -50%)" }}
          title={tonalityTitle(waveformKey)}
        >
          {camelotCode(waveformKey)}
        </span>
      )}
      {/* D-536: complete marker in the badge style of the key/BPM badges, top right;
          visible only at coverage == 1.0 (a growing recording shows no marker) */}
      {showWaveform && waveformComplete && (
        <span
          data-testid={`${testIds.row}-waveform-complete`}
          className="absolute right-1 top-1 z-10 hidden rounded bg-emerald-800 px-1 text-xs text-emerald-100 md:block"
          title="Aufnahme vollständig"
        >
          Vollständig
        </span>
      )}
      {/* D-499: BPM at the right end of the waveform, vertically centered, desktop only
          (hidden below md); live value while recording, total BPM after completion */}
      {showWaveform && waveformBpm != null && (
        <span
          data-testid={`${testIds.row}-waveform-bpm`}
          className="absolute right-1 top-1/2 z-10 hidden -translate-y-1/2 text-xs text-neutral-400 md:block"
        >
          {Math.round(waveformBpm)} BPM
        </span>
      )}
      {isCurrent && (
        <span
          className="absolute inset-y-0 left-0 bg-emerald-800/40 animate-[queue-wipe-in_300ms_ease-out]"
          style={{ width: `${qProgress}%` }}
          data-testid={testIds.bar}
        />
      )}
      {/* block 8: wipe-out copy of the previous current row's fill for 300 ms after a song change */}
      {wipeOutWidthPct !== null && !isCurrent && (
        <span
          className="absolute inset-y-0 left-0 bg-emerald-800/40 animate-[queue-wipe-out_300ms_ease-in]"
          style={{ width: `${wipeOutWidthPct}%` }}
          aria-hidden="true"
        />
      )}
      {/* B6 + E8: position number vertically centered in front of the cover, fixed
          width (D-476, aendert D-463: w-[35px] instead of w-12, still fits three-digit
          positions like "#999" without wrap) so the remaining content never shifts;
          D-463: right-aligned so the gap from the position text to the cover equals
          the gap from the cover to the text block */}
      <span className="relative z-10 w-[35px] shrink-0 self-center text-center text-neutral-400">#{item.position}</span>
      {item.cover_url && (
        // MOD-398 (D-088): queue covers are 48x48 (h-12 w-12); relative + z-10 above the progress fill
        <img
          src={item.cover_url}
          alt=""
          className={`cover-img relative z-10 h-12 w-12 rounded object-cover ${onCoverClick ? "cursor-pointer" : ""}`}
          data-testid={testIds.cover}
          onClick={onCoverClick ? () => onCoverClick(item) : undefined}
        />
      )}
      {/* D-108: three text lines next to the cover (cover spans all lines);
          all three lines always render so row heights stay stable; z-10 above the waveform */}
      <span className="relative z-10 min-w-0 flex-1">
        {/* E8 + D-463: all three lines truncate at every breakpoint; the artist line is
            neutral-400 in every view and at every breakpoint like in the admin playlist cards */}
        <div className="truncate">{item.title}</div>
        <div className="truncate text-neutral-400">{item.artist}</div>
        <div className="truncate">
          {isCurrent ? (
            // current row: the duration slot carries the interpolated "m:ss von m:ss"
            <span data-testid={testIds.progress}>
              {formatDuration(progressMs)} von {formatDuration(item.duration_ms)}
            </span>
          ) : (
            formatDuration(item.duration_ms)
          )}
          {trailing && (
            <>
              {" · "}
              {trailing}
            </>
          )}
        </div>
      </span>
      {actions && <span className="relative z-10 shrink-0">{actions}</span>}
    </li>
  );
});
