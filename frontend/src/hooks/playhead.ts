import { useSmoothProgress, type ProgressSource } from "./polling";
import { playheadPercent } from "../lib/playhead";

// D-565: shared playhead hook - all three render sites (SongDetailDialog, PublicHome,
// UserView) run the current song position animation through this one hook. It builds on
// the rAF-based useSmoothProgress (hooks/polling.ts, smoothStepMs easing from
// lib/progress.ts), so every site shares the exact same animation; percent is the pure
// playheadPercent of lib/playhead.ts for the rendered marker/bar width.
export function usePlayhead(current: ProgressSource | null | undefined): { progressMs: number; percent: number } {
  const progressMs = useSmoothProgress(current);
  const percent = playheadPercent(progressMs, current?.duration_ms ?? 0);
  return { progressMs, percent };
}
