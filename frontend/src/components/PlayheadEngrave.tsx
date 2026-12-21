import { memo } from "react";
import type { PlayheadEngraveState } from "../lib/playheadEngrave";

// D-626: laser-engraver overlay at the playhead while the current song records
// contiguous blocks. Pure overlay - the playhead position itself is never changed
// (pointer-events-none). Width runs from the playhead to the last newly arrived
// block, so growing blocks are not covered. Sparks at the playhead edge use a fixed
// pseudo-random pattern (nth-child delays). Pause fades the overlay out (1.5 s),
// resume fades it in - via the data-paused attribute on the element.
export const PlayheadEngrave = memo(function PlayheadEngrave({
  state,
  testId,
}: {
  state: PlayheadEngraveState;
  testId: string;
}) {
  const { percent, widthPercent, paused } = state;
  if (widthPercent <= 0) return null;
  return (
    <span
      aria-hidden="true"
      data-testid={testId}
      data-paused={paused ? "true" : "false"}
      className="playhead-engrave pointer-events-none absolute inset-y-0 z-10"
      style={{ left: `${percent}%`, width: `${widthPercent}%` }}
    >
      {/* sparks at the playhead edge (left edge of the overlay) */}
      <span className="playhead-engrave-spark" style={{ left: 0 }} />
      <span className="playhead-engrave-spark" style={{ left: 1 }} />
      <span className="playhead-engrave-spark" style={{ left: 2 }} />
    </span>
  );
});
