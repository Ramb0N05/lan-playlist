// ANF-157: mandatory attribution components, implemented once and reused everywhere.
export function SpotifyAttribution() {
  return (
    <span className="attribution-spotify text-xs text-neutral-400" data-testid="attribution-spotify">
      Daten von Spotify
    </span>
  );
}

export function SunriseAttribution() {
  return (
    <span className="attribution-sunrise text-xs text-neutral-400" data-testid="attribution-sunrise">
      Sonnenaufgangszeiten von sunrise-sunset.org
    </span>
  );
}
