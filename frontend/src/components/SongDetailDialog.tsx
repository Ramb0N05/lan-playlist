// D-446: song detail dialog on the public home - opened by clicking a queue cover
// (cover-{position}) or the large current cover (current-cover-large). Shows all song
// details untruncated, a Spotify track link with copy button (same pattern as the
// playlist link box) and the song's plays/partial-plays from the loaded charts data.
import { useState } from "react";
import { Button, Card, formatDuration } from "./ui";
import { copyText } from "../lib/clipboard";

export interface SongDetail {
  position: number;
  title: string;
  artist: string;
  duration_ms: number;
  added_by: string | null;
  privileged: boolean;
  added_at: string | null;
  spotify_track_id: string | null;
  plays: number | null;
  partial_plays: number | null;
}

export function SongDetailDialog({ song, onClose }: { song: SongDetail; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  const trackUrl = song.spotify_track_id ? `https://open.spotify.com/track/${song.spotify_track_id}` : null;

  const copyLink = async () => {
    if (!trackUrl) return;
    const ok = await copyText(trackUrl);
    setCopied(ok);
    if (ok) setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60"
      data-testid="song-detail-dialog"
      onClick={onClose}
    >
      <Card className="w-96 max-w-[92vw] space-y-1 text-sm" >
        <div onClick={(e) => e.stopPropagation()}>
          <h2 className="mb-2 text-lg font-semibold" data-testid="song-detail-title">{song.title}</h2>
          <div data-testid="song-detail-artist">{song.artist}</div>
          <div data-testid="song-detail-duration">Dauer: {formatDuration(song.duration_ms)}</div>
          <div data-testid="song-detail-position">Position: #{song.position}</div>
          <div data-testid="song-detail-user">{song.privileged ? "Privileged (kein Nutzer)" : `Von: ${song.added_by ?? "–"}`}</div>
          <div data-testid="song-detail-added-at">
            Zugabe-Zeitpunkt: {song.added_at ? new Date(song.added_at).toLocaleString("de-DE") : "–"}
          </div>
          <div data-testid="song-detail-plays">Plays: {song.plays ?? "–"}</div>
          <div data-testid="song-detail-partial-plays">Partial-Plays: {song.partial_plays ?? "–"}</div>
          {trackUrl && (
            <div className="flex flex-wrap items-center gap-2 pt-1" data-testid="song-detail-link-box">
              <a href={trackUrl} target="_blank" rel="noreferrer" className="text-emerald-400 underline" data-testid="song-detail-link">
                Track auf Spotify öffnen
              </a>
              <Button variant="ghost" onClick={copyLink} testId="copy-song-link">
                {copied ? "Link kopiert!" : "Link kopieren"}
              </Button>
            </div>
          )}
          <div className="pt-2">
            <Button variant="ghost" onClick={onClose} testId="song-detail-close">
              Schließen
            </Button>
          </div>
        </div>
      </Card>
    </div>
  );
}
