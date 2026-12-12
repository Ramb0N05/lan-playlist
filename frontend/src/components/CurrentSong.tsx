// MOD-365: shared current-song line + queue-state hint, rendered identically on the
// public page and the monitoring page (same texts, same data-testid logic).
import { formatDuration } from "./ui";

export interface CurrentSongLineProps {
  title: string | null;
  artist: string | null;
  addedBy: string | null;
  isPlaying: boolean;
  paused: boolean;
  progressMs: number;
  durationMs: number;
  deviceName: string | null;
  progressTestId?: string;
  deviceTestId?: string;
}

export function CurrentSongLine({
  title,
  artist,
  addedBy,
  isPlaying,
  paused,
  progressMs,
  durationMs,
  deviceName,
  progressTestId = "current-progress",
  deviceTestId = "current-device",
}: CurrentSongLineProps) {
  if (!title) {
    return <span>Zurzeit läuft kein Song.</span>;
  }
  return (
    <>
      {isPlaying ? "Läuft gerade" : "Pausiert"}: {title} – {artist}
      {addedBy ? ` (von ${addedBy})` : ""}
      {paused && (
        <span data-testid="paused-marker" className="ml-1 rounded bg-amber-800 px-1 text-xs">
          pausiert
        </span>
      )}
      {" · "}
      <span data-testid={progressTestId}>
        {formatDuration(progressMs)} von {formatDuration(durationMs)}
      </span>
      {deviceName && (
        <span data-testid={deviceTestId}> · auf „{deviceName}“</span>
      )}
    </>
  );
}

// MOD-388: queue-state badge definitions (text + color per state), replacing the former
// long hint texts; rendered identically on the public and the monitoring page.
export const QUEUE_STATE_BADGES: Record<string, { text: string; className: string }> = {
  foreign_playlist: { text: "Andere Playlist", className: "bg-amber-800" },
  manual_queue: { text: "Manuelle Warteschlange", className: "bg-amber-800" },
  unknown: { text: "Unbekannter Kontext", className: "bg-indigo-800" },
};

export function QueueStateHint({ state, hasTrack }: { state: string | null | undefined; hasTrack: boolean }) {
  // MOD-378/MOD-388: identical badge logic on public and monitoring; renders ONLY for the
  // three concrete states - no fallback: "ok", null, undefined or any other value -> no element
  if (!hasTrack || !state) return null;
  const badge = QUEUE_STATE_BADGES[state];
  if (!badge) return null;
  return (
    <span className={`rounded px-1 text-xs ${badge.className}`} data-testid="queue-state-hint" data-queue-state={state}>
      {badge.text}
    </span>
  );
}
