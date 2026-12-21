// E6: shared queue-song card (D-429 markup) used by the public queue (PublicHome)
// and by "Meine Songs" (UserView) - identical look: position, 48x48 cover, three
// text lines (title / artist / duration \u00b7 optional trailing; D-463: no add timestamp),
// current-song highlight with progress fill and the 300 ms queue-wipe-in/out animation.
import { memo, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { formatDuration } from "./ui";
import { Playhead } from "./Playhead";
import { PlayheadEngrave } from "./PlayheadEngrave";
import type { PlayheadEngraveState } from "../lib/playheadEngrave";
import { WaveformDisplay } from "./WaveformDisplay";
import type { Tonality } from "../lib/tonality";
import { exportWaveformJson } from "../lib/export";

export interface QueueSongItem {
  position: number | null; // B4: null for removed songs (ENTFERNT, no position number)
  removed?: boolean; // B4: played song removed from the Spotify playlist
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
export function useQueueWipe<T extends { position: number | null; song_id?: number | null; duration_ms: number }>(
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
  waveformLoading = false,
  waveformTotalBlocks,
  waveformLive = false,
  showWaveform = true,
  waveformBpm,
  waveformKey,
  waveformCoverage,
  waveformCoverageDone = false,
  waveformCoverageInvalidated = false, // D-623: done + invalidated -> amber "!"
  waveformCoveragePulsing = false,
  engrave = null, // D-626: laser-engraver overlay state for the current song
  waveformEnergy = null,
  waveformPulse = false,
  waveformFlags = null,
  featuresVisible = true, // D-603: passed through to WaveformDisplay (feature-group icons only)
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
  waveformLoading?: boolean; // W1: batch still fetching -> pulsing placeholder at the waveform spot
  waveformTotalBlocks?: number; // D-533: total grid ceil(durationMs/100) - fixed bar positions from the left
  waveformLive?: boolean; // D-533: true only for the actively recording current card (rect render path)
  showWaveform?: boolean; // D-470: false in mode "off" - no waveform is rendered at all
  waveformBpm?: number | null; // D-499: daemon mode - BPM at the right end of the waveform, desktop only
  waveformKey?: Tonality | null; // D-515: daemon mode - Camelot key badge before the BPM badge, desktop only
  waveformCoverage?: number; // D-575: coverage in percent 0..100 (replaces the D-536 complete marker); undefined -> no circle
  waveformCoverageDone?: boolean; // D-575: 100% or completed -> check mark, emerald, no pulse
  waveformCoverageInvalidated?: boolean; // D-623: done + invalidated -> amber "!" (re-record pending)
  waveformCoveragePulsing?: boolean; // D-575: red shadow pulse while the current song records
  engrave?: PlayheadEngraveState | null; // D-626: laser-engraver overlay at the playhead while recording
  waveformEnergy?: number | null; // D-549: daemon mode - energy score 0..100 (null -> no badge)
  waveformPulse?: boolean; // D-544: badges of the current song pulse while initial/full_revalidation recording
  waveformFlags?: Record<string, string[]> | null; // D-572: daemon mode - per-block feature flags (null -> no flag data)
  featuresVisible?: boolean; // D-603: false -> feature-group icons hidden (tints stay), default true
}) {
  const qProgress = isCurrent && item.duration_ms > 0 ? Math.min(100, (progressMs / item.duration_ms) * 100) : 0;
  const removed = !!item.removed; // B4: ENTFERNT card - grayscale, stamp, no position number
  return (
    <li
      data-testid={testIds.row}
      data-removed={removed || undefined}
      // B6: every queue row is its own card; E8: no border (aendert D-429), the position
      // span gets a fixed width (room for three-digit positions) so the rest never shifts.
      // R5: opacity sits on the li as before; the grayscale moved to a CSS rule on all
      // children EXCEPT the .entfernt-stamp (index.css), so the stamp keeps its full red
      className={`relative flex h-[72px] items-center gap-1 overflow-hidden rounded-lg px-2 py-1 ${
        isCurrent ? "font-semibold text-emerald-300" : ""
      } ${removed ? "opacity-70" : ""}`}
    >
      {/* B4: diagonal red ENTFERNT stamp over the removed card */}
      {removed && (
        <span className="entfernt-stamp" data-testid={`${testIds.row}-removed-stamp`} aria-hidden="true">
          ENTFERNT
        </span>
      )}
      {/* D-453/D-541: waveform (bars + Energy/Tonart/BPM badge row) as a dezent background
          over the whole card, behind all content, via the shared WaveformDisplay helper;
          D-470: in mode "off" nothing waveform-related is rendered at all; D-485:
          without data the component renders nothing (no placeholder) */}
      {showWaveform && (
        <WaveformDisplay
          values={waveform}
          testId={`${testIds.row}-waveform`}
          totalBlocks={waveformTotalBlocks}
          live={waveformLive}
          loading={waveformLoading}
          tonality={waveformKey}
          bpm={waveformBpm}
          energy={waveformEnergy}
          badgesDesktopOnly
          pulse={waveformPulse}
          keyTestId={`${testIds.row}-waveform-key`}
          bpmTestId={`${testIds.row}-waveform-bpm`}
          energyTestId={`${testIds.row}-waveform-energy`}
          featureFlags={waveformFlags}
          featuresVisible={featuresVisible}
          // D-575: coverage circle inside the waveform display, desktop only (hidden
          // md:flex) - replaces the former D-536 complete marker of this card
          coverage={waveformCoverage}
          coverageDone={waveformCoverageDone}
          coverageInvalidated={waveformCoverageInvalidated}
          coveragePulsing={waveformCoveragePulsing}
          coverageTestId={waveformCoverage != null ? `${testIds.row}-waveform-coverage` : undefined}
          coverageDesktopOnly
          // D-584: waveform JSON export button next to the coverage circle (same size and
          // desktop-only rule); rendered only when waveform data and a track id exist
          onExportWaveform={waveform && item.spotify_track_id ? () => void exportWaveformJson(item.spotify_track_id!) : undefined}
          exportTestId={waveform && item.spotify_track_id ? `${testIds.row}-waveform-coverage-export` : undefined}
        />
      )}
      {/* D-565: the current row's fill bar is the shared "bar" playhead variant */}
      {isCurrent && <Playhead variant="bar" percent={qProgress} testId={testIds.bar} />}
      {/* D-625: additionally the thin "line" playhead on the card (above waveform and
          fill bar); D-626: the laser-engraver overlay while contiguous blocks record */}
      {isCurrent && <Playhead variant="line" percent={qProgress} testId={`${testIds.bar}-line`} />}
      {isCurrent && engrave?.active && <PlayheadEngrave state={engrave} testId={`${testIds.bar}-engrave`} />}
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
      {/* D-604: waveform-text-shadow on the card text lines (they sit above the waveform) */}
      {/* B4: removed cards show no position number */}
      {!removed && (
        <span className="waveform-text-shadow relative z-10 w-[35px] shrink-0 self-center text-center text-neutral-400">#{item.position}</span>
      )}
      {removed && <span className="relative z-10 w-[35px] shrink-0" aria-hidden="true" />}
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
            neutral-400 in every view and at every breakpoint like in the admin playlist cards;
            D-604: waveform-text-shadow on all three text lines (above the waveform) */}
        <div className="waveform-text-shadow truncate">{item.title}</div>
        <div className="waveform-text-shadow truncate text-neutral-400">{item.artist}</div>
        <div className="waveform-text-shadow truncate">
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
