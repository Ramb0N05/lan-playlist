// D-446: song detail dialog - opened by clicking a cover (public queue cover-{position},
// large current cover current-cover-large, UserView my-song-cover-{id}, admin playlist
// cover-{id} mobile+table, admin monitoring monitoring-cover-large). D-458: position as
// "#{position} " prefix before the title, "Letzte Plays"/"Läuft voraussichtlich
// in" lines, user line with the queue badge logic; plays/partial-plays/last_plays/eta are
// fetched from the DB-only endpoint /api/public/songs/{song_id}/play-info when the song
// has an internal id (without song_id the play infos stay "-"). D-465: large centered
// square cover (side = min(300px, dialog inner width)), "Letzte Plays" as a bullet list
// with a single space between date and time, line order plays/partial/eta/last-plays.
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { Button, Card, formatDuration } from "./ui";
import { copyText } from "../lib/clipboard";

export interface SongDetail {
  song_id: number | null;
  position: number;
  title: string;
  artist: string;
  duration_ms: number;
  added_by: string | null;
  added_by_role?: string | null;
  added_by_role_display_name?: string | null;
  default_role?: string | null;
  privileged: boolean;
  added_at: string | null;
  spotify_track_id: string | null;
  cover_url?: string | null;
  cover_url_300?: string | null;
}

interface PlayInfo {
  plays: number;
  partial_plays: number;
  last_plays: string[];
  eta_ms: number | null;
}

export function SongDetailDialog({ song, onClose }: { song: SongDetail; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  const trackUrl = song.spotify_track_id ? `https://open.spotify.com/track/${song.spotify_track_id}` : null;
  const cover = song.cover_url_300 || song.cover_url || null;
  // D-458: play stats come from the DB-only play-info endpoint (replaces the charts
  // position match of D-446); without a song_id the query stays disabled and the
  // play infos render as "-"
  const playInfo = useQuery<PlayInfo>({
    queryKey: ["song-play-info", song.song_id],
    queryFn: () => api.get<PlayInfo>(`/api/public/songs/${song.song_id}/play-info`),
    enabled: song.song_id != null,
    refetchOnWindowFocus: false,
  });
  const plays = playInfo.data?.plays ?? null;
  const partialPlays = playInfo.data?.partial_plays ?? null;
  // D-465: exactly one space between date and time (no comma), one bullet per timestamp
  const lastPlays = (playInfo.data?.last_plays ?? []).map(
    (t) => `${new Date(t).toLocaleDateString("de-DE")} ${new Date(t).toLocaleTimeString("de-DE")}`,
  );
  const etaMs = playInfo.data?.eta_ms ?? null;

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
          {/* D-458: position as "#{position} " prefix directly before the title */}
          <h2 className="mb-2 text-lg font-semibold" data-testid="song-detail-title">#{song.position} {song.title}</h2>
          {/* D-465: large cover, horizontally centered, always square, side = min(300px,
              dialog inner width); fixed 16px gap to the text below */}
          {cover && (
            <img
              src={cover}
              alt=""
              className="cover-img mx-auto mb-4 block aspect-square rounded object-cover"
              style={{ width: "min(300px, 100%)" }}
              data-testid="song-detail-cover"
            />
          )}
          <div data-testid="song-detail-artist">{song.artist}</div>
          <div data-testid="song-detail-duration">Dauer: {formatDuration(song.duration_ms)}</div>
          <div data-testid="song-detail-user">
            {song.privileged ? (
              <span className="whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid="privileged-badge-song-detail">
                Privileged (kein Nutzer)
              </span>
            ) : (
              <>
                Von: {song.added_by ?? "–"}
                {song.added_by_role && song.added_by_role !== song.default_role && (
                  <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid="role-badge-song-detail">
                    {song.added_by_role_display_name ?? song.added_by_role}
                  </span>
                )}
              </>
            )}
          </div>
          <div data-testid="song-detail-added-at">
            Zugabe-Zeitpunkt: {song.added_at ? new Date(song.added_at).toLocaleString("de-DE") : "–"}
          </div>
          <div data-testid="song-detail-plays">Plays: {plays ?? "–"}</div>
          <div data-testid="song-detail-partial-plays">Partial-Plays: {partialPlays ?? "–"}</div>
          {/* D-458/D-465: "-" when eta_ms is null; line order plays, partial, eta, last plays */}
          <div data-testid="song-detail-eta">Läuft voraussichtlich in: {etaMs != null ? formatDuration(etaMs) : "–"}</div>
          {/* D-465: up to 3 play timestamps as a bullet list, date and time separated by exactly one space */}
          <div data-testid="song-detail-last-plays">
            Letzte Plays:{" "}
            {lastPlays.length ? (
              <ul className="list-disc pl-5">
                {lastPlays.map((p) => (
                  <li key={p}>{p}</li>
                ))}
              </ul>
            ) : (
              "–"
            )}
          </div>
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
