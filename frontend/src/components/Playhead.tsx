import { memo } from "react";

// D-565: shared playhead marker, memoized. variant "line" is the thin position line on
// the dialog waveform (song-detail-playhead), variant "bar" is the filled progress bar
// of the current queue card (progress-bar on PublicHome, my-song-progress-bar on
// UserView). The previous inline markup of both variants lives here unchanged.
export const Playhead = memo(function Playhead({
  variant,
  percent,
  testId,
}: {
  variant: "line" | "bar";
  percent: number;
  testId: string;
}) {
  if (variant === "line") {
    // D-625: z-10 keeps the line above the waveform (z-0) and the fill bar on the cards
    return <span className="absolute inset-y-0 z-10 w-0.5 bg-emerald-400" style={{ left: `${percent}%` }} data-testid={testId} />;
  }
  return (
    <span
      className="absolute inset-y-0 left-0 bg-emerald-800/40 animate-[queue-wipe-in_300ms_ease-out]"
      style={{ width: `${percent}%` }}
      data-testid={testId}
    />
  );
});
