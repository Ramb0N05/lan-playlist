// ANF-050..053: public start page - status, queue, stats, charts, login button, attributions.
// Status polls every 5 s; the progress display interpolates locally with a 1 s tick (no network).
import { useEffect, useRef, useState } from "react";
import { STATUS_POLL_INTERVAL_MS, usePollingQuery, useSmoothProgress } from "../hooks/polling";
import type { PublicStats, PublicStatus } from "../api/types";
import { ResetSourceAttribution, SpotifyAttribution } from "../components/Attribution";
import { CurrentSongLine, QueueStateHint } from "../components/CurrentSong";
import { SquareCover } from "../components/SquareCover";
import { Button, Card, formatDuration } from "../components/ui";
import { copyText } from "../lib/clipboard";
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

interface ChartData {
  per_user: { name: string; songs: number; minutes: number }[];
  adds_per_day: { day: string; count: number }[];
  plays_per_song: { title: string; plays: number; position: number }[]; // block 7 + B1: position for the category labels
  partial_plays_per_song: { title: string; plays: number; position: number }[]; // E2: partially played songs (daemon-confirmed below threshold)
}

export function PublicHome({ onLogin, isLoggedIn = false }: { onLogin: () => void; isLoggedIn?: boolean }) {
  const status = usePollingQuery<PublicStatus>(["public-status"], "/api/public/status", { refetchInterval: STATUS_POLL_INTERVAL_MS });
  const stats = usePollingQuery<PublicStats>(["public-stats"], "/api/public/stats");
  const charts = usePollingQuery<ChartData>(["public-charts"], "/api/public/stats/charts");
  const [copied, setCopied] = useState(false);

  const s = status.data;
  // block 8: frame-accurate local progress (rAF) - polls only correct the base value
  const progressMs = useSmoothProgress(s?.current ?? null);

  // one-shot refetch at the expected song end (or after 30 s at the latest), re-planned
  // after each refetch; based on the server position so the rAF progress tick (block 8)
  // does not reset the timer every frame
  useEffect(() => {
    if (!s?.current || !s.current.is_playing || s.current.duration_ms <= 0) return;
    const serverPos = s.current.position_ms ?? s.current.progress_ms ?? 0;
    const remaining = s.current.duration_ms - serverPos;
    if (remaining <= 0) return;
    const id = setTimeout(() => status.refetch(), Math.min(remaining, 30_000));
    return () => clearTimeout(id);
  }, [s, status]);

  const progressPct =
    s?.current && s.current.duration_ms > 0 ? Math.min(100, (progressMs / s.current.duration_ms) * 100) : 0;

  // B6: plays chart data (drives the dynamic chart height); B1: category label "#{position} {title}"
  const playsData = (charts.data?.plays_per_song ?? []).map((p) => ({ name: `#${p.position} ${p.title}`, Abspielungen: p.plays }));
  // E2: identical representation for partially played songs (own chart below)
  const partialPlaysData = (charts.data?.partial_plays_per_song ?? []).map((p) => ({ name: `#${p.position} ${p.title}`, "Teilweise": p.plays }));

  // block 8: progress-fill animation state - the width itself advances per rAF tick
  // (no per-poll transition restart); mount/unmount via <= 300 ms clip-path wipe; the
  // unmount copy keeps the old bar visible for 300 ms so it wipes out instead of popping
  const currentQueuePos =
    s?.queue?.find((q) => !!s.current && s.current.song_id !== null && s.current.song_id === q.song_id)?.position ?? null;
  const [exitingBar, setExitingBar] = useState<{ position: number; widthPct: number } | null>(null);
  const lastBarRef = useRef<{ position: number; widthPct: number } | null>(null);
  const prevPosRef = useRef<number | null>(null);
  useEffect(() => {
    const prev = prevPosRef.current;
    prevPosRef.current = currentQueuePos;
    if (prev !== null && prev !== currentQueuePos) {
      const last = lastBarRef.current;
      if (last && last.position === prev) {
        setExitingBar(last);
        const id = setTimeout(() => setExitingBar(null), 300); // matches queue-wipe-out duration
        return () => clearTimeout(id);
      }
    }
    return undefined;
  }, [currentQueuePos]);

  const copyPlaylistLink = async () => {
    if (!s?.playlist_url) return;
    const ok = await copyText(s.playlist_url);
    setCopied(ok);
    if (ok) setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="mx-auto max-w-3xl space-y-4 p-4" data-testid="public-home">
      <header className="flex items-center justify-between">
        {/* block 11: event name next to the headline when an event is active */}
        <h1 className="text-2xl font-bold">LAN-Playlist{s?.event ? ` · ${s.event.name}` : ""}</h1>
        {!isLoggedIn && (
          <Button onClick={onLogin} testId="login-button">
            Anmelden
          </Button>
        )}
      </header>

      <Card>
        {s?.event ? (
          // C3/C4: heading lives in the left content column; desktop (md+) the large
          // square cover is the right column spanning the full card inner height;
          // mobile the cover is its own square row below the content
          <div className="flex flex-col gap-3 md:flex-row md:items-start">
            <div className="min-w-0 flex-1 space-y-1 text-sm" data-testid="public-status">
              <h2 className="mb-2 text-lg font-semibold">Aktueller Status</h2>
              <div>Veranstaltung: {s.event.name}</div>
              {s.current ? (
                <div data-testid="current-song">
                  {/* MOD-365: shared line, identical to the monitoring page */}
                  <CurrentSongLine
                    title={s.current.title}
                    artist={s.current.artist}
                    addedBy={s.current.added_by}
                    isPlaying={s.current.is_playing}
                    paused={s.current.paused}
                    progressMs={progressMs}
                    durationMs={s.current.duration_ms}
                    deviceName={s.active_device_name}
                  />
                </div>
              ) : (
                <div data-testid="current-song">
                  <CurrentSongLine title={null} artist={null} addedBy={null} isPlaying={false} paused={false} progressMs={0} durationMs={0} deviceName={null} />
                </div>
              )}
              {/* MOD-364: same queue-state hint logic as the monitoring page */}
              <QueueStateHint state={s.current?.queue_state} hasTrack={!!s.current} />
              <div>Gesamtlaufzeit der Playlist: {formatDuration(s.total_duration_ms)}</div>
              <div>
                {/* block 10: plain "Nächster Reset:" + reset-mode label as its own span */}
                Nächster Reset:{" "}
                {s.next_reset_ts ? new Date(s.next_reset_ts).toLocaleString("de-DE") : "–"}
                <ResetSourceAttribution label={s.reset_mode_label || "Sonnenaufgang"} />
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
            {s.current && (s.current.cover_url_300 || s.current.cover_url) && (
              // C3/C11: large square cover (300x300 source preferred); no placeholder without a song
              <SquareCover src={s.current.cover_url_300 || s.current.cover_url || ""} testId="current-cover-large" />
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
              // MOD-385: highlight via the internal song id; null current song_id -> no match
              const isCurrent = !!s.current && s.current.song_id !== null && s.current.song_id === q.song_id;
              const qProgress =
                isCurrent && s.current && s.current.duration_ms > 0
                  ? Math.min(100, (progressMs / s.current.duration_ms) * 100)
                  : 0;
              if (isCurrent) lastBarRef.current = { position: q.position, widthPct: qProgress };
              return (
                <li
                  key={q.position}
                  data-testid={`queue-item-${q.position}`}
                  // B6: every queue row is its own card (border like the mobile admin cards)
                  className={`relative flex items-center gap-2 overflow-hidden rounded-lg border border-neutral-800 px-2 py-1 ${
                    isCurrent ? "font-semibold text-emerald-300" : ""
                  }`}
                >
                  {isCurrent && (
                    <span
                      className="absolute inset-y-0 left-0 bg-emerald-800/40 animate-[queue-wipe-in_300ms_ease-out]"
                      style={{ width: `${qProgress}%` }}
                      data-testid="progress-bar"
                    />
                  )}
                  {/* block 8: wipe-out copy of the previous current row's fill for 300 ms after a song change */}
                  {exitingBar && exitingBar.position === q.position && !isCurrent && (
                    <span
                      className="absolute inset-y-0 left-0 bg-emerald-800/40 animate-[queue-wipe-out_300ms_ease-in]"
                      style={{ width: `${exitingBar.widthPct}%` }}
                      aria-hidden="true"
                    />
                  )}
                  {/* B6: position number always vertically centered in front of the cover */}
                  <span className="relative z-10 shrink-0 self-center text-neutral-400">#{q.position}</span>
                  {q.cover_url && (
                    // MOD-398 (D-088): queue covers on the public page are 48x48 (h-12 w-12);
                    // block 5: relative + z-10 so the cover renders above the progress fill
                    <img src={q.cover_url} alt="" className="relative z-10 h-12 w-12 rounded object-cover" data-testid={`cover-${q.position}`} />
                  )}
                  {/* D-108: three text lines next to the cover (cover spans all lines);
                      all three lines always render so row heights stay stable */}
                  <span className="relative min-w-0 flex-1">
                    <div>{q.title}</div>
                    <div>{q.artist}</div>
                    <div>
                      {isCurrent ? (
                        // current row: the duration slot carries the interpolated "m:ss von m:ss"
                        <span data-testid={`queue-progress-${q.position}`}>
                          {formatDuration(progressMs)} von {formatDuration(s.current!.duration_ms)}
                        </span>
                      ) : (
                        formatDuration(q.duration_ms)
                      )}
                      {" · "}
                      {/* B1: add timestamp between duration and user (de-DE locale, e.g. "14.12.2026, 06:39") */}
                      {q.added_at ? new Date(q.added_at).toLocaleString("de-DE") : ""}
                      {" · "}
                      {q.privileged ? (
                        <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={`privileged-badge-${q.position}`}>
                          Privileged
                        </span>
                      ) : (
                        q.added_by && (
                          <>
                            {q.added_by}
                            {q.added_by_role && q.added_by_role !== s.default_role && (
                              <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-${q.position}`}>
                                {q.added_by_role_display_name ?? q.added_by_role}
                              </span>
                            )}
                          </>
                        )
                      )}
                    </div>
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
        </div>
        {/* block 7: charts stacked vertically, third chart = plays per song */}
        <div className="mt-3 space-y-4">
          {/* B1: heading outside the chart wrapper; the chart alone owns a fixed height
              so ResponsiveContainer always measures a definite size; bar entry animation
              disabled so resizes/refetches can never freeze bars at width 0 */}
          <div data-testid="chart-public-users">
            <h3 className="mb-1 text-sm font-semibold">Songs je Nutzer</h3>
            <div className="h-32">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={(charts.data?.per_user ?? []).map((u) => ({ name: u.name, Songs: u.songs }))}>
                  <XAxis dataKey="name" />
                  <YAxis allowDecimals={false} />
                  <Tooltip />
                  <Bar dataKey="Songs" fill="#10b981" isAnimationActive={false} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
          <div data-testid="chart-public-days">
            <h3 className="mb-1 text-sm font-semibold">Zugaben je Tag</h3>
            <div className="h-32">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={(charts.data?.adds_per_day ?? []).map((d) => ({ Tag: d.day, Zugaben: d.count }))}>
                  <XAxis dataKey="Tag" />
                  <YAxis allowDecimals={false} />
                  <Tooltip />
                  <Bar dataKey="Zugaben" fill="#6366f1" isAnimationActive={false} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
          {/* B6: horizontal bars with a category axis and a height that grows with the
              entry count, so every song title stays fully readable even at the backend
              cap of 10 entries (testid unchanged) */}
          <div style={{ height: Math.max(160, 56 + playsData.length * 30) }} data-testid="chart-public-plays">
            <h3 className="mb-1 text-sm font-semibold">Abspielungen je Song</h3>
            <div style={{ height: "calc(100% - 1.5rem)" }}>
              <ResponsiveContainer width="100%" height="100%">
                <BarChart layout="vertical" data={playsData}>
                  <XAxis type="number" allowDecimals={false} />
                  <YAxis type="category" dataKey="name" width={150} interval={0} tick={{ fontSize: 12 }} />
                  <Tooltip />
                  <Bar dataKey="Abspielungen" fill="#f59e0b" isAnimationActive={false} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
          {/* E2: partially played songs (>= 1 daemon-confirmed second below the
              threshold) - identical representation as "Abspielungen je Song" */}
          <div style={{ height: Math.max(160, 56 + partialPlaysData.length * 30) }} data-testid="chart-public-partial-plays">
            <h3 className="mb-1 text-sm font-semibold">Teilweise Abspielungen je Song</h3>
            <div style={{ height: "calc(100% - 1.5rem)" }}>
              <ResponsiveContainer width="100%" height="100%">
                <BarChart layout="vertical" data={partialPlaysData}>
                  <XAxis type="number" allowDecimals={false} />
                  <YAxis type="category" dataKey="name" width={150} interval={0} tick={{ fontSize: 12 }} />
                  <Tooltip />
                  <Bar dataKey="Teilweise" fill="#38bdf8" isAnimationActive={false} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
        </div>
      </Card>

      <footer className="flex gap-3">
        <SpotifyAttribution />
      </footer>
    </div>
  );
}
