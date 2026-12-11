// ANF-050..053: public start page - status, queue, stats, login button, attributions.
import { useState } from "react";
import { usePollingQuery } from "../hooks/polling";
import type { PublicStats, PublicStatus } from "../api/types";
import { SpotifyAttribution, SunriseAttribution } from "../components/Attribution";
import { Button, Card, formatDuration } from "../components/ui";
import { copyText } from "../lib/clipboard";

export function PublicHome({ onLogin, isLoggedIn = false }: { onLogin: () => void; isLoggedIn?: boolean }) {
  const status = usePollingQuery<PublicStatus>(["public-status"], "/api/public/status");
  const stats = usePollingQuery<PublicStats>(["public-stats"], "/api/public/stats");
  const [showSunrise, setShowSunrise] = useState(true);
  const [copied, setCopied] = useState(false);

  const s = status.data;

  const copyPlaylistLink = async () => {
    if (!s?.playlist_url) return;
    const ok = await copyText(s.playlist_url);
    setCopied(ok);
    if (ok) setTimeout(() => setCopied(false), 2000);
  };
  return (
    <div className="mx-auto max-w-3xl space-y-4 p-4" data-testid="public-home">
      <header className="flex items-center justify-between">
        <h1 className="text-2xl font-bold">LAN-Playlist</h1>
        {!isLoggedIn && (
          <Button onClick={onLogin} testId="login-button">
            Anmelden
          </Button>
        )}
      </header>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Aktueller Status</h2>
        {s?.event ? (
          <div className="space-y-1 text-sm" data-testid="public-status">
            <div>Veranstaltung: {s.event.name}</div>
            {s.current ? (
              <div data-testid="current-song">
                Läuft gerade: {s.current.title} – {s.current.artist}
                {s.current.added_by ? ` (von ${s.current.added_by})` : ""}
              </div>
            ) : (
              <div>Zurzeit läuft kein Song.</div>
            )}
            <div>Gesamtlaufzeit der Playlist: {formatDuration(s.total_duration_ms)}</div>
            <div>
              Nächster Reset (Sonnenaufgang):{" "}
              {s.next_reset_ts ? new Date(s.next_reset_ts).toLocaleString("de-DE") : "–"}
              {showSunrise && <SunriseAttribution />}
            </div>
            {s.playlist_url && (
              <div className="flex flex-wrap items-center gap-2" data-testid="playlist-link-box">
                <a
                  href={s.playlist_url}
                  target="_blank"
                  rel="noreferrer"
                  className="text-emerald-400 underline"
                  data-testid="playlist-link"
                >
                  Playlist auf Spotify öffnen
                </a>
                <Button variant="ghost" onClick={copyPlaylistLink} testId="copy-playlist-link">
                  {copied ? "Link kopiert!" : "Link kopieren"}
                </Button>
              </div>
            )}
          </div>
        ) : (
          <div>Es ist aktuell keine Veranstaltung aktiv.</div>
        )}
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Warteschlange</h2>
        <ul className="space-y-1 text-sm" data-testid="queue">
          {s?.queue?.length ? (
            s.queue.map((q) => (
              <li key={q.position}>
                {q.position}. {q.title} – {q.artist} ({formatDuration(q.duration_ms)})
                {q.added_by ? ` – ${q.added_by}` : ""}
              </li>
            ))
          ) : (
            <li>Die Warteschlange ist leer.</li>
          )}
        </ul>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Statistik</h2>
        <div className="space-y-1 text-sm" data-testid="public-stats">
          <div>Gesamtzahl Songs: {stats.data?.total_songs ?? 0}</div>
          <div>Hinzugefügte Gesamtlaufzeit: {formatDuration(stats.data?.total_duration_ms ?? 0)}</div>
          {stats.data?.top_songs?.length ? (
            <div>Top-Songs: {stats.data.top_songs.map((t) => `${t.title} (${t.count}×)`).join(", ")}</div>
          ) : null}
        </div>
      </Card>

      <footer className="flex gap-3">
        <SpotifyAttribution />
      </footer>
    </div>
  );
}
