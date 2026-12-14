// D-462: logo motif rotation - day_index % 3 over the fixed motif order; the nav logo
// uses the normal variant, the favicon links switch to the active motif's set.
export const LOGO_MOTIFS = ["playlist-moshpit", "grumpy-listener", "siren-note"] as const;
export type LogoMotif = (typeof LOGO_MOTIFS)[number];

export function motifForDayIndex(dayIndex: number): LogoMotif {
  const i = ((dayIndex % LOGO_MOTIFS.length) + LOGO_MOTIFS.length) % LOGO_MOTIFS.length;
  return LOGO_MOTIFS[i];
}

export function logoUrl(motif: LogoMotif): string {
  return `/logos/logo-${motif}.svg`;
}

const FAVICON_FILES: Record<string, string> = {
  svg: "favicon.svg",
  png32: "favicon-32x32.png",
  png16: "favicon-16x16.png",
  ico: "favicon.ico",
  apple: "apple-touch-icon.png",
};

// Swap every favicon link element in <head> to the active motif's set (runtime rotation).
export function applyFaviconSet(motif: LogoMotif): void {
  for (const [key, file] of Object.entries(FAVICON_FILES)) {
    const el = document.querySelector<HTMLLinkElement>(`link[data-favicon-key="${key}"]`);
    if (el) el.href = `/favicons/${motif}/${file}`;
  }
}
