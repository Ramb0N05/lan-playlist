import { useEffect, useRef, useState } from "react";
import { engraveBlocks, engraveGeometry, type PlayheadEngraveState } from "../lib/playheadEngrave";
import { playheadPercent } from "../lib/playhead";
import { useSmoothProgress } from "./polling";
import type { PublicStatus } from "../api/types";

// D-626/D-635: laser-engraver animation state for the playhead sites (SongDetailDialog,
// PublicHome/UserView via QueueSongCard). Tracks the max eligible live block index
// monotonically (endBlock never shrinks within a play) and derives the overlay
// geometry via engraveGeometry: the strip spans between the playhead and the last
// new block and always ends at the playhead when the blocks lie left of it.
export function usePlayheadEngrave(current: PublicStatus["current"] | null | undefined): PlayheadEngraveState | null {
  // D-626: same smoothed rAF progress as the playhead itself (usePlayhead), so the
  // engrave overlay's left edge tracks the rendered line exactly
  const progressMs = useSmoothProgress(current ?? null);
  const durationMs = current?.duration_ms ?? 0;
  const percent = playheadPercent(progressMs, durationMs);
  const liveKeys = Object.keys(current?.waveform_live ?? {}).map(Number);
  const playheadBlock = Math.floor(progressMs / 100);
  const res = engraveBlocks({
    recordMode: current?.waveform_record_mode ?? null,
    liveBlockIndices: liveKeys,
    playheadBlock,
    recordingStatus: current?.waveform_recording_status ?? null,
  });
  // endBlock is monotone per play: keep the max seen while the same track plays
  const trackId = current?.spotify_track_id ?? null;
  const lastRef = useRef<{ trackId: string | null; endBlock: number }>({ trackId: null, endBlock: -1 });
  if (lastRef.current.trackId !== trackId) {
    lastRef.current = { trackId, endBlock: res.endBlock };
  } else if (res.endBlock > lastRef.current.endBlock) {
    lastRef.current.endBlock = res.endBlock;
  }
  const endBlock = lastRef.current.endBlock;
  const [paused, setPaused] = useState(false);
  useEffect(() => {
    setPaused(current?.paused === true);
  }, [current?.paused]);
  if (!current) return null;
  // D-635: overlay between playhead and last received block (left of the playhead
  // in the normal case), sparks at the playhead edge
  const geo = engraveGeometry(percent, endBlock, durationMs);
  return { active: res.active, paused, percent, ...geo };
}
