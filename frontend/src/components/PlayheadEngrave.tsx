import { memo, type CSSProperties } from "react";
import type { PlayheadEngraveState } from "../lib/playheadEngrave";

// D-626/D-635: laser-engraver overlay while the current song records contiguous
// blocks. Pure overlay - the playhead position itself is never changed
// (pointer-events-none). The strip spans between the playhead and the last newly
// arrived block (left of the playhead in the normal case); sparks sit at the
// playhead edge (sparkEdge), using a fixed pseudo-random pattern (nth-child delays).
// Pause fades the overlay out (1.5 s), resume fades it in - via data-paused.
export const PlayheadEngrave = memo(function PlayheadEngrave({
  state,
  testId,
}: {
  state: PlayheadEngraveState;
  testId: string;
}) {
  const { leftPercent, widthPercent, paused, sparkEdge } = state;
  if (widthPercent <= 0) return null;
  const sparkStyle = (offset: number): CSSProperties =>
    sparkEdge === "right" ? { right: offset } : { left: offset };
  return (
    <span
      aria-hidden="true"
      data-testid={testId}
      data-paused={paused ? "true" : "false"}
      data-spark-edge={sparkEdge}
      className="playhead-engrave pointer-events-none absolute inset-y-0 z-10"
      style={{ left: `${leftPercent}%`, width: `${widthPercent}%` }}
    >
      {/* sparks at the playhead edge of the overlay */}
      <span className="playhead-engrave-spark" style={sparkStyle(0)} />
      <span className="playhead-engrave-spark" style={sparkStyle(1)} />
      <span className="playhead-engrave-spark" style={sparkStyle(2)} />
    </span>
  );
});
