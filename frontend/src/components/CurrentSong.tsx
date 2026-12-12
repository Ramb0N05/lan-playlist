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

export const QUEUE_STATE_HINTS: Record<string, string> = {
  foreign_playlist: "Hinweis: Es wird gerade eine fremde Playlist abgespielt (nicht die Veranstaltungs-Playlist).",
  manual_queue: "Hinweis: Der aktuelle Song ist nicht in der Veranstaltungs-Warteschlange (z. B. manuell über den Spotify-Client eingereiht).",
  unknown: "Hinweis: Wiedergabe-Kontext unbekannt – der Song kann nicht der Veranstaltungs-Warteschlange zugeordnet werden.",
};

export function QueueStateHint({ state, hasTrack }: { state: string | null | undefined; hasTrack: boolean }) {
  // MOD-378: identical hint logic on public and monitoring; a hint renders ONLY for the
  // three concrete states - no fallback: "ok", null, undefined or any other value -> no element
  if (!hasTrack || !state) return null;
  const text = QUEUE_STATE_HINTS[state];
  if (!text) return null;
  return (
    <div className="text-amber-400" data-testid="queue-state-hint" data-queue-state={state}>
      {text}
    </div>
  );
}
