// D-565: pure playhead percentage helper (no React imports) so it is unit-testable with
// plain Node - see frontend/tests/playhead_unit_check.mjs, wired into ui_dom_check.py.
// Shared by all three playhead render sites (SongDetailDialog line marker, the current
// queue card's fill bar on PublicHome and UserView) via hooks/playhead.ts +
// components/Playhead.tsx.

// playhead position in percent of the song, clamped to 0..100; duration <= 0 (or NaN)
// yields 0 so a missing duration never produces a bogus marker position
export function playheadPercent(progressMs: number, durationMs: number): number {
  if (!(durationMs > 0)) return 0;
  const pct = (progressMs / durationMs) * 100;
  if (!(pct > 0)) return 0; // NaN / negative -> 0
  return Math.min(100, pct);
}

// D-585: the next song of the cyclic queue - the entry with position currentPosition + 1,
// wrapping around to the lowest position (the queue is cyclic, D-465); null when the queue
// is empty or no entry carries a spotify_track_id. Used for the early song-change detection
// (useSongChangePrewarm in hooks/polling.ts) purely from the existing status data.
export function nextQueueSongId(
  queue: readonly { position: number | null; spotify_track_id?: string | null }[],
  currentPosition: number,
): string | null {
  if (!queue.length) return null;
  // B4: removed entries carry position null and are never "next"
  const active = queue.filter((q) => q.position != null);
  if (!active.length) return null;
  const next = active.find((q) => q.position === currentPosition + 1);
  const fallback = next ?? active.reduce((a, b) => ((a.position ?? 0) <= (b.position ?? 0) ? a : b));
  return fallback?.spotify_track_id ?? null;
}
