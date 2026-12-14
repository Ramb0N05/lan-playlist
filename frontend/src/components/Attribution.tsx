// ANF-157: mandatory attribution components, implemented once and reused everywhere.
export function SpotifyAttribution() {
  return (
    <span className="attribution-spotify text-xs text-neutral-400" data-testid="attribution-spotify">
      Daten von Spotify
    </span>
  );
}

// block 10: source of the reset time = label of the configured reset mode (block 12),
// rendered as one inline-block span (wraps as a whole) with spacing to the previous text
export function ResetSourceAttribution({ label }: { label: string }) {
  return (
    <span className="attribution-reset-source ml-2 inline-block text-xs text-neutral-400" data-testid="attribution-reset-source">
      {label}
    </span>
  );
}
