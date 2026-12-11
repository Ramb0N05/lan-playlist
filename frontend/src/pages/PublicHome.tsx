// ANF-050..053: public start page - status, queue, stats, charts, login button, attributions.
// Status polls every 5 s; the progress display interpolates locally with a 1 s tick (no network).
import { useEffect, useState } from "react";
import { STATUS_POLL_INTERVAL_MS, usePlaybackProgress, usePollingQuery } from "../hooks/polling";
import type { PublicStats, PublicStatus } from "../api/types";
import { SpotifyAttribution, SunriseAttribution } from "../components/Attribution";
import { Button, Card, formatDuration } from "../components/ui";
import { copyText } from "../lib/clipboard";
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

interface ChartData {
  per_user: { name: string; songs: number; minutes: number }[];
  adds_per_day: { day: string; count: number }[];
}

export function PublicHome({ onLogin, isLoggedIn = false }: { onLogin: () => void; isLoggedIn?: boolean }) {
  const status = usePollingQuery<PublicStatus>(["public-status"], "/api/public/status", { refetchInterval: STATUS_POLL_INTERVAL_MS });
  const stats = usePollingQuery<PublicStats>(["public-stats"], "/api/public/stats");
  const charts = usePollingQuery<ChartData>(["public-charts"], "/api/public/stats/charts");
  const [showSunrise, setShowSunrise] = useState(true);
  const [copied, setCopied] = useState(false);

  const s = status.data;
  const progressMs = usePlaybackProgress(s);

  // one-shot refetch at the expected song end (or after 30 s at the latest), re-planned after each refetch
  useEffect(() => {
    if (!s?.current || !s.current.is_playing || s.current.duration_ms <= 0) return;
    const remaining = s.current.duration_ms - progressMs;
    if (remaining <= 0) return;
    const id = setTimeout(() => status.refetch(), Math.min(remaining, 30_000));
    return () => clearTimeout(id);
  }, [s, progressMs, status]);

  const progressPct =
    s?.current && s.current.duration_ms > 0 ? Math.min(100, (progressMs / s.current.duration_ms) * 100) : 0;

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
                {s.current.is_playing ? "Läuft gerade" : "Pausiert"}: {s.current.title} – {s.current.artist}
                {s.current.added_by ? ` (von ${s.current.added_by})` : ""}
                {s.current.paused && (
                  <span data-testid="paused-marker" className="ml-1 rounded bg-amber-800 px-1 text-xs">
                    pausiert
                  </span>
                )}
                {" · "}
                <span data-testid="current-progress">
                  {formatDuration(progressMs)} von {formatDuration(s.current.duration_ms)}
                </span>
                {s.active_device_name && (
                  <span data-testid="current-device"> · auf „{s.active_device_name}“</span>
                )}
                <div data-testid="playback-source" className="text-xs text-gray-400">
                  Quelle: {s.current.source === "daemon" ? "Daemon" : "Web API"}
                  {s.current.observed_at ? ` · beobachtet um ${new Date(s.current.observed_at).toLocaleTimeString("de-DE")}` : ""}
                </div>
              </div>
            ) : (
              <div>Zurzeit läuft kein Song.</div>
            )}
            {s.foreign_context && (
              <div className="text-amber-400" data-testid="foreign-context-warning">
                Hinweis: Es wird gerade eine fremde Playlist abgespielt (nicht die Veranstaltungs-Playlist).
              </div>
            )}
            <div>Gesamtlaufzeit der Playlist: {formatDuration(s.total_duration_ms)}</div>
            <div>
              Nächster Reset (Sonnenaufgang):{" "}
              {s.next_reset_ts ? new Date(s.next_reset_ts).toLocaleString("de-DE") : "–"}
              {showSunrise && s.sunrise_source === "api" && <SunriseAttribution />}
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
            s.queue.map((q) => {
              const isCurrent = s.current_track_id === q.spotify_track_id && !!s.current;
              const qProgress =
                isCurrent && s.current && s.current.duration_ms > 0
                  ? Math.min(100, (progressMs / s.current.duration_ms) * 100)
                  : 0;
              return (
                <li
                  key={q.position}
                  data-testid={`queue-item-${q.position}`}
                  className={`relative flex items-center gap-2 overflow-hidden rounded px-2 py-1 ${
                    isCurrent ? "font-semibold text-emerald-300" : ""
                  }`}
                >
                  {isCurrent && (
                    <span
                      className="absolute inset-y-0 left-0 bg-emerald-800/40"
                      style={{ width: `${qProgress}%` }}
                      data-testid="progress-bar"
                    />
                  )}
                  {q.cover_url && (
                    <img src={q.cover_url} alt="" className="h-8 w-8 rounded object-cover" data-testid={`cover-${q.position}`} />
                  )}
                  <span className="relative">
                    {q.position}. {q.title} – {q.artist} ({formatDuration(q.duration_ms)})
                    {q.privileged ? (
                      <span className="ml-1 rounded bg-indigo-800 px-1 text-xs" data-testid={`privileged-badge-${q.position}`}>
                        Privileged
                      </span>
                    ) : (
                      q.added_by && (
                        <>
                          {" – "}
                          {q.added_by}
                          {q.added_by_role && q.added_by_role !== s.default_role && (
                            <span className="ml-1 rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-${q.position}`}>
                              {q.added_by_role}
                            </span>
                          )}
                        </>
                      )
                    )}
                    {isCurrent && (
                      <span className="ml-1" data-testid={`queue-progress-${q.position}`}>
                        ({formatDuration(progressMs)} von {formatDuration(s.current!.duration_ms)})
                      </span>
                    )}
                  </span>
                </li>
              );
            })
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
        <div className="mt-3 grid gap-4 md:grid-cols-2">
          <div className="h-40" data-testid="chart-public-users">
            <h3 className="mb-1 text-sm font-semibold">Songs je Nutzer</h3>
            <ResponsiveContainer>
              <BarChart data={(charts.data?.per_user ?? []).map((u) => ({ name: u.name, Songs: u.songs }))}>
                <XAxis dataKey="name" />
                <YAxis allowDecimals={false} />
                <Tooltip />
                <Bar dataKey="Songs" fill="#10b981" />
              </BarChart>
            </ResponsiveContainer>
          </div>
          <div className="h-40" data-testid="chart-public-days">
            <h3 className="mb-1 text-sm font-semibold">Zugaben je Tag</h3>
            <ResponsiveContainer>
              <BarChart data={(charts.data?.adds_per_day ?? []).map((d) => ({ Tag: d.day, Zugaben: d.count }))}>
                <XAxis dataKey="Tag" />
                <YAxis allowDecimals={false} />
                <Tooltip />
                <Bar dataKey="Zugaben" fill="#6366f1" />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </Card>

      <footer className="flex gap-3">
        <SpotifyAttribution />
      </footer>
    </div>
  );
}
