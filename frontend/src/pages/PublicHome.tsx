// ANF-050..053: public start page - status, queue, stats, charts, login button, attributions.
// Status polls every 2 s (D-483); the progress display interpolates locally with a 1 s tick (no network).
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { statusRefetchInterval, usePollingQuery, useSongChangePrewarm } from "../hooks/polling";
import { usePlayhead } from "../hooks/playhead";
import { usePlayheadEngrave } from "../hooks/playheadEngrave";
import type { Me, PublicStats, PublicStatus } from "../api/types";
import { VolumeSlider } from "../components/VolumeSlider";
import { ResetSourceAttribution, SpotifyAttribution } from "../components/Attribution";
import { CurrentSongLine, QueueStateHint } from "../components/CurrentSong";
import { QueueSongCard, useQueueWipe } from "../components/QueueSongCard";
import { SongDetailDialog, type SongDetail } from "../components/SongDetailDialog";
import { SquareCover } from "../components/SquareCover";
import { Button, Card, IconBtn, formatDuration } from "../components/ui";
import { useFeaturesVisible } from "../hooks/featuresVisible";
import { copyText } from "../lib/clipboard";
import { waveformBatchPredicate } from "../lib/waveformInvalidate";
import { isRecordingActive } from "../lib/waveformLive";
import { cardCoverage } from "../lib/coverage";
import { resetModeLabel } from "../lib/resetModes";
import { formatDateTime } from "../lib/datetime";
import { cardWaveform, useWaveforms, WAVEFORM_GROW_REFETCH_MIN_MS } from "../hooks/waveforms";
import { useStatusStream } from "../hooks/liveStream";
import { StatsCharts, type StatsChartData } from "../components/StatsCharts";

type ChartData = StatsChartData;

type QueueEntry = NonNullable<PublicStatus["queue"]>[number];

// D-456: shared line format for "Zuletzt hinzugefügt" and "Als nächstes" - identical
// representation, user attribution with the same badge logic as the queue entries
// (privileged -> Privileged badge, else "von {name}" plus role badge for non-default roles)
function StatusSongLine({
  label,
  item,
  defaultRole,
  testId,
  roleBadgeTestId,
  privilegedBadgeTestId,
}: {
  label: string;
  item: QueueEntry;
  defaultRole: string | undefined;
  testId: string;
  roleBadgeTestId: string;
  privilegedBadgeTestId: string;
}) {
  return (
    <div data-testid={testId}>
      {label}: {item.title} · {item.artist} · {formatDuration(item.duration_ms)}
      {item.privileged ? (
        <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={privilegedBadgeTestId}>
          Privileged
        </span>
      ) : (
        item.added_by && (
          <>
            {" · von "}
            {item.added_by}
            {item.added_by_role && item.added_by_role !== defaultRole && (
              <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={roleBadgeTestId}>
                {item.added_by_role_display_name ?? item.added_by_role}
              </span>
            )}
          </>
        )
      )}
    </div>
  );
}

export function PublicHome({ onLogin, isLoggedIn = false }: { onLogin: () => void; isLoggedIn?: boolean }) {
  const queryClient = useQueryClient();
  // D-603: per-user feature-icon visibility for the queue cards (persisted via /api/me)
  const { featuresVisible, toggleFeaturesVisible } = useFeaturesVisible();
  // D-492: adaptive poll - 1 s while a daemon recording is needed, else 5 s
  const status = usePollingQuery<PublicStatus>(["public-status"], "/api/public/status", { refetchInterval: statusRefetchInterval });
  const stats = usePollingQuery<PublicStats>(["public-stats"], "/api/public/stats");
  const charts = usePollingQuery<ChartData>(["public-charts"], "/api/public/stats/charts");
  // D-453: one batched waveform request for all queue tracks (long staleTime);
  // D-470: in mode "off" no waveform fetch happens at all
  const waveformMode = status.data?.waveform_source ?? "daemon"; // D-490: backend default is daemon
  // D-506: live position + waveform blocks arrive via SSE in daemon mode (poll stays 5 s)
  useStatusStream(waveformMode === "daemon");
  // W1: daemon mode loads waveforms in batches (current song first); loadingIds feeds the per-card placeholder
  const waveforms = useWaveforms(status.data?.queue?.map((q) => q.spotify_track_id) ?? [], waveformMode !== "off", waveformMode, status.data?.current?.spotify_track_id ?? null);
  const [copied, setCopied] = useState(false);
  // D-446/D-458: song detail dialog (queue covers + large current cover open it)
  const [detail, setDetail] = useState<SongDetail | null>(null);

  const s = status.data;

  // volume slider on the public page: mode-dependent writability (everyone: all,
  // admin: only logged-in users with controls.volume, schedule: read-only)
  const me = useQuery<Me>({ queryKey: ["me"], queryFn: () => api.get("/api/auth/me"), retry: false });
  const hatControlsVolume = !!me.data?.permissions?.["controls.volume"];
  const volumeMode = s?.volume_mode ?? null;
  const writable = volumeMode === "everyone" || (volumeMode === "admin" && hatControlsVolume);
  const [volumeOverride, setVolumeOverride] = useState<number | null>(null);
  useEffect(() => {
    if (s?.volume_percent != null) setVolumeOverride(null);
  }, [s?.volume_percent]);
  // B5: fallback 50 (backend sends 50 only as fallback; null still means "unknown" -> 50)
  const sliderValue =
    volumeMode === "schedule"
      ? (s?.volume_schedule_percent ?? s?.volume_percent ?? 50)
      : (volumeOverride ?? s?.volume_percent ?? 50);
  const setVolume = useMutation({
    mutationFn: (percent: number) => api.post("/api/public/playback/volume", { percent }),
    onSuccess: (_data, percent) => {
      setVolumeOverride(percent);
      queryClient.invalidateQueries({ queryKey: ["public-status"] });
      queryClient.invalidateQueries({ queryKey: ["monitoring"] });
    },
  });

  const openDetail = (q: {
    position: number | null; // B4: null for removed queue entries
    title: string;
    artist: string;
    duration_ms: number;
    added_by?: string | null;
    added_by_role?: string | null;
    added_by_role_display_name?: string | null;
    privileged?: boolean;
    added_at?: string | null;
    spotify_track_id?: string | null;
    song_id?: number | null;
    cover_url?: string | null;
    cover_url_300?: string | null;
    cover_url_large?: string | null;
  }) => {
    // D-458: plays/partial-plays/last_plays/eta are fetched by the dialog itself from
    // /api/public/songs/{song_id}/play-info (no more charts position match)
    setDetail({
      song_id: q.song_id ?? null,
      position: q.position,
      title: q.title,
      artist: q.artist,
      duration_ms: q.duration_ms,
      added_by: q.added_by ?? null,
      added_by_role: q.added_by_role ?? null,
      added_by_role_display_name: q.added_by_role_display_name ?? null,
      default_role: s?.default_role ?? null,
      privileged: !!q.privileged,
      added_at: q.added_at ?? null,
      spotify_track_id: q.spotify_track_id ?? null,
      cover_url: q.cover_url ?? null,
      cover_url_300: q.cover_url_300 ?? null,
      cover_url_large: q.cover_url_large ?? null,
    });
  };

  // D-446/D-458: the large current cover opens the dialog for the current song (queue
  // entry preferred for user/role/privileged/added_at, else the current playback fields)
  const openCurrentDetail = () => {
    if (!s?.current) return;
    const q = s.queue?.find((e) => s.current?.song_id != null && e.song_id === s.current.song_id);
    openDetail(
      q ?? {
        position: s.current.position,
        title: s.current.title,
        artist: s.current.artist,
        duration_ms: s.current.duration_ms,
        added_by: s.current.added_by,
        added_by_role: null,
        added_by_role_display_name: null,
        privileged: false,
        added_at: null,
        spotify_track_id: s.current.spotify_track_id,
        song_id: s.current.song_id,
        cover_url: s.current.cover_url,
        cover_url_300: s.current.cover_url_300,
        cover_url_large: s.current.cover_url_large ?? null,
      }
    );
  };
  // block 8 + D-565: frame-accurate local progress (rAF) via the shared usePlayhead hook -
  // polls only correct the base value; progressMs stays available for the time display
  const { progressMs } = usePlayhead(s?.current ?? null);
  // D-626: laser-engraver overlay state for the current song (rendered on its card)
  const engrave = usePlayheadEngrave(s?.current ?? null);

  // D-585: one-shot refetch at the expected song end (or after 30 s at the latest) plus a
  // safety-net refetch right after the boundary when the next queue song is known - shared
  // hook (also used by UserView), based on the server position so the rAF progress tick
  // does not reset the timer every frame
  useSongChangePrewarm(s, status.refetch);

  const progressPct =
    s?.current && s.current.duration_ms > 0 ? Math.min(100, (progressMs / s.current.duration_ms) * 100) : 0;

  // block 8 + E6: progress-fill animation state lives in the shared useQueueWipe hook -
  // the unmount copy keeps the old bar visible for 300 ms so it wipes out instead of popping
  const { exitingBar } = useQueueWipe(s?.queue, s?.current?.song_id ?? null, progressMs);

  // D-486: on a song change (incl. "song playing" -> "no song") the finished daemon
  // recording is served via the waveforms endpoint - invalidate the waveform queries so
  // the finalized wave shows on the previous card without a reload (staleTime is 30 min,
  // so without this the client would never refetch); the api mode refetch is DB-only.
  // D-628: only the batches containing the PREVIOUS song are invalidated - a global
  // invalidation also refetched the new song's batch (and the still-recording one),
  // causing visible waveform reloads on every song change
  const prevWaveTrackRef = useRef<string | null>(null);
  useEffect(() => {
    const tid = s?.current?.spotify_track_id ?? null;
    const prev = prevWaveTrackRef.current;
    prevWaveTrackRef.current = tid;
    if (prev !== null && prev !== tid) {
      queryClient.invalidateQueries({
        queryKey: ["waveforms"],
        predicate: waveformBatchPredicate(prev),
      });
    }
  }, [s?.current?.spotify_track_id, queryClient]);

  // D-493: while the current song records in daemon mode (growing/partial and the
  // collected block count grows), refresh the waveform queries in a controlled way -
  // the gate is checked on a 1 s timer (the status data itself may not change between
  // polls), the invalidate fires at most every 5 s, never on the 1 s poll tick; the
  // song-change invalidation (D-486) stays
  const wfGrowRef = useRef({ at: 0, seen: -1 });
  useEffect(() => {
    const cur = s?.current;
    if (waveformMode !== "daemon" || !cur?.spotify_track_id) return;
    const st = cur.waveform_recording_status;
    if (st !== "growing" && st !== "partial") return;
    const id = setInterval(() => {
      const c = queryClient.getQueryData<PublicStatus>(["public-status"])?.current;
      // D-503/D-506: blocks_collected is the play frontier (0 without a session); the
      // growth signal for the controlled refetch is the number of live 100 ms values
      const blocks = Object.keys(c?.waveform_live ?? {}).length;
      const now = Date.now();
      const ref = wfGrowRef.current;
      if (blocks > ref.seen && now - ref.at >= WAVEFORM_GROW_REFETCH_MIN_MS) {
        wfGrowRef.current = { at: now, seen: blocks };
        queryClient.invalidateQueries({ queryKey: ["waveforms"] });
      }
    }, 1_000);
    return () => clearInterval(id);
  }, [waveformMode, s?.current?.spotify_track_id, s?.current?.waveform_recording_status, queryClient]);

  const copyPlaylistLink = async () => {
    if (!s?.playlist_url) return;
    const ok = await copyText(s.playlist_url);
    setCopied(ok);
    if (ok) setTimeout(() => setCopied(false), 2000);
  };

  // D-533 (render performance): per-track waveform values are derived ONCE per status/
  // waveforms data change (not per rAF progress frame), so the memoized cards below receive
  // referentially stable props and only the current card re-renders on progress frames
  const wfByTrack = useMemo(() => {
    const m = new Map<string, ReturnType<typeof cardWaveform>>();
    for (const q of s?.queue ?? []) {
      if (q.spotify_track_id) m.set(q.spotify_track_id, cardWaveform(waveformMode, q.spotify_track_id, q.duration_ms, waveforms.data?.waveforms, s?.current ?? null, waveforms.data?.flags, waveforms.data?.invalidated));
    }
    return m;
  }, [waveformMode, waveforms.data, s?.current, s?.queue]);
  // the currently recording card is the only "live" one (individual rects, bar-in keyframes)
  // D-629: "recording active" = a record mode is reported, independent of the row status
  const currentSong = s?.current ?? null;
  const liveTrackId = currentSong && isRecordingActive(currentSong) ? currentSong.spotify_track_id : null;
  // stable testIds per queue position (memoized -> memo() on the card sees stable props);
  // B4: removed entries have position null and get song-id-based ids instead
  const testIdsByPos = useMemo(() => {
    const m = new Map<number, { row: string; cover: string; progress: string; bar: string }>();
    for (const q of s?.queue ?? []) {
      if (q.position == null) continue;
      m.set(q.position, { row: `queue-item-${q.position}`, cover: `cover-${q.position}`, progress: `queue-progress-${q.position}`, bar: "progress-bar" });
    }
    return m;
  }, [s?.queue]);
  // stable trailing node per queue position (badge logic unchanged)
  const trailingByPos = useMemo(() => {
    const m = new Map<number, ReactNode>();
    for (const q of s?.queue ?? []) {
      if (q.position == null) continue;
      m.set(
        q.position,
        q.privileged ? (
          <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={`privileged-badge-${q.position}`}>
            Privileged
          </span>
        ) : (
          q.added_by && (
            <>
              {q.added_by}
              {q.added_by_role && q.added_by_role !== s?.default_role && (
                <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-${q.position}`}>
                  {q.added_by_role_display_name ?? q.added_by_role}
                </span>
              )}
            </>
          )
        ),
      );
    }
    return m;
  }, [s?.queue, s?.default_role]);
  const openDetailCb = useCallback((q: Parameters<typeof openDetail>[0]) => openDetail(q), [s?.default_role]); // eslint-disable-line react-hooks/exhaustive-deps

  // D-447: the queue entry with the latest added_at (empty queue -> no line);
  // B4: removed entries (position null) are not candidates
  const activeQueue = s?.queue?.filter((q) => q.position != null) ?? [];
  const lastAdded = activeQueue.length ? activeQueue.reduce((a, b) => ((b.added_at ?? "") >= (a.added_at ?? "") ? b : a)) : null;
  // D-456: next-up song - no current song -> smallest queue position; current song with
  // position p -> smallest position > p; none left -> no line (B4: active entries only)
  const nextUp = (() => {
    const q = activeQueue;
    if (!q.length) return null;
    if (!s?.current) return q.reduce((a, b) => (a.position! <= b.position! ? a : b));
    const curPos = s.current.position;
    const candidates = q.filter((e) => e.position! > curPos);
    if (!candidates.length) return null;
    return candidates.reduce((a, b) => (a.position! <= b.position! ? a : b));
  })();

  return (
    <div className="mx-auto max-w-5xl space-y-4 p-4" data-testid="public-home">
      <header className="flex items-center justify-between">
        {/* block 11: event name next to the headline when an event is active */}
        <h1 className="text-2xl font-bold">LAN-Playlist{s?.event ? ` · ${s.event.name}` : ""}</h1>
        {/* D-455: the header login button is desktop-only (md+); on mobile only the
            nav button (nav-login) stays visible */}
        {!isLoggedIn && (
          <Button onClick={onLogin} testId="login-button" className="hidden md:inline-flex">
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
              {/* D-466: "Nächster Reset" directly after the event line (with the shared
                  attribution), then a clear vertical gap before the playback block */}
              <div>
                {/* block 10 + D-443: plain "Nächster Reset:" + the shared dropdown label as its own span */}
                Nächster Reset:{" "}
                {s.next_reset_ts ? formatDateTime(s.next_reset_ts) : "–"}
                <ResetSourceAttribution label={resetModeLabel(s.sunrise_source)} />
              </div>
              {/* D-474 (aendert D-466): "Gesamtlaufzeit der Playlist" directly after
                  "Nächster Reset" (with attribution); the h-8 gap stays before the playback block */}
              <div>Gesamtlaufzeit der Playlist: {formatDuration(s.total_duration_ms)}</div>
              {/* D-466: gap at least two normal line distances */}
              <div aria-hidden="true" className="h-8" />
              {s.current ? (
                <div data-testid="current-song">
                  {/* MOD-365 + D-466: shared line, identical to the monitoring page; same
                      structure as "Als nächstes"/"Zuletzt hinzugefügt" with the badge logic;
                      D-448: the public page no longer shows the playback device (monitoring keeps it) */}
                  <CurrentSongLine
                    title={s.current.title}
                    artist={s.current.artist}
                    addedBy={s.current.added_by}
                    isPlaying={s.current.is_playing}
                    paused={s.current.paused}
                    progressMs={progressMs}
                    durationMs={s.current.duration_ms}
                    deviceName={null}
                    privileged={s.current.privileged}
                    addedByRole={s.current.added_by_role}
                    addedByRoleDisplayName={s.current.added_by_role_display_name}
                    defaultRole={s.default_role}
                    roleBadgeTestId="role-badge-current-song"
                    privilegedBadgeTestId="privileged-badge-current-song"
                  />
                </div>
              ) : (
                <div data-testid="current-song">
                  <CurrentSongLine title={null} artist={null} addedBy={null} isPlaying={false} paused={false} progressMs={0} durationMs={0} deviceName={null} />
                </div>
              )}
              {/* MOD-364: same queue-state hint logic as the monitoring page */}
              <QueueStateHint state={s.current?.queue_state} hasTrack={!!s.current} />
              {/* D-456: "Als nächstes" directly after the current-song line, same format as last-added */}
              {nextUp && (
                <StatusSongLine
                  label="Als nächstes"
                  item={nextUp}
                  defaultRole={s.default_role}
                  testId="next-up-song"
                  roleBadgeTestId="role-badge-next-up-song"
                  privilegedBadgeTestId="privileged-badge-next-up-song"
                />
              )}
              {/* D-447 + D-456: own line for the most recently added queue song (no line when empty) */}
              {lastAdded && (
                <StatusSongLine
                  label="Zuletzt hinzugefügt"
                  item={lastAdded}
                  defaultRole={s.default_role}
                  testId="last-added-song"
                  roleBadgeTestId="role-badge-last-added-song"
                  privilegedBadgeTestId="privileged-badge-last-added-song"
                />
              )}
              {/* D-466: second clear gap before the playlist link */}
              <div aria-hidden="true" className="h-8" />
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
            {s.current && (s.current.cover_url_large || s.current.cover_url_300 || s.current.cover_url) && (
              // C3/C11: large square cover (300x300 source preferred); no placeholder without a song
              // D-446: clicking it opens the song detail dialog
              <SquareCover src={s.current.cover_url_large || s.current.cover_url_300 || s.current.cover_url || ""} testId="current-cover-large" onClick={openCurrentDetail} />
            )}
          </div>
        ) : (
          <div>Es ist aktuell keine Veranstaltung aktiv.</div>
        )}
      </Card>

      {s?.volume_mode != null && (
        <Card>
          <h2 className="mb-2 text-lg font-semibold">Lautstärke</h2>
          <div className="flex flex-wrap items-end gap-2" data-testid="public-volume-box">
            <VolumeSlider
              testId="public-volume-slider"
              label="Lautstärke"
              value={sliderValue}
              readOnly={volumeMode === "schedule"}
              disabled={!writable && volumeMode !== "schedule"}
              onCommit={(percent) => setVolume.mutate(percent)}
            />
          </div>
          {volumeMode === "schedule" && (
            <div className="mt-1 text-xs text-neutral-400" data-testid="public-volume-schedule-hint">
              automatisch nach Zeitplan
            </div>
          )}
        </Card>
      )}

      <Card>
        {/* D-603: feature-icon toggle right next to the heading in the same row */}
        <div className="mb-2 flex items-center justify-between gap-2">
          <h2 className="text-lg font-semibold">Warteschlange</h2>
          <IconBtn
            testId="toggle-features-queue"
            title={featuresVisible ? "Feature-Icons ausblenden" : "Feature-Icons anzeigen"}
            onClick={toggleFeaturesVisible}
            emerald={featuresVisible}
          >
            {featuresVisible ? "👁" : "🙈"}
          </IconBtn>
        </div>
        <ul className="space-y-1 text-sm" data-testid="queue">
          {s?.queue?.length ? (
            s.queue.map((q) => {
              // MOD-385: highlight via the internal song id; null current song_id -> no match
              const isCurrent = !!s.current && s.current.song_id !== null && s.current.song_id === q.song_id;
              // D-533: waveform from the memoized per-track map (stable reference between frames)
              const wf = q.spotify_track_id ? wfByTrack.get(q.spotify_track_id) : undefined;
              // W1: per-card loading placeholder while this track's batch is still fetching
              const wfLoading = q.spotify_track_id ? waveforms.loadingIds.includes(q.spotify_track_id) : false;
              // D-499: BPM badge (daemon mode) - live value for the current song from the
              // status poll, stored total BPM for finished recordings via the bpms map
              const wfBpm =
                waveformMode === "daemon" && s?.current && s.current.spotify_track_id === q.spotify_track_id
                  ? (s.current.waveform_bpm ?? null)
                  : (waveforms.data?.bpms?.[q.spotify_track_id] ?? null);
              // D-515/D-519: Camelot key badge - live value of the current song (api: Spotify
              // audio-features, daemon: daemon-reported), else the keys map of the endpoint
              const wfKey =
                s?.current && s.current.spotify_track_id === q.spotify_track_id
                  ? (s.current.waveform_key ?? waveforms.data?.keys?.[q.spotify_track_id] ?? null)
                  : (waveforms.data?.keys?.[q.spotify_track_id] ?? null);
              // D-549: energy badge - live value of the current song from the status, else the energies map
              const wfEnergy =
                waveformMode === "daemon"
                  ? isCurrent && s?.current && s.current.spotify_track_id === q.spotify_track_id
                    ? (s.current.waveform_energy ?? null)
                    : (waveforms.data?.energies?.[q.spotify_track_id] ?? null)
                  : null;
              // D-575/D-579: per-card coverage (lib/coverage.ts cardCoverage) - present
              // counted from the effectively stored wave (wf.values), not the play frontier
              const cov = cardCoverage({
                totalBlocks: wf?.totalBlocks,
                durationMs: q.duration_ms,
                values: wf?.values ?? null,
                isCurrent,
                complete: waveforms.data?.completes?.[q.spotify_track_id ?? ""] ?? false,
                invalidated: waveforms.data?.invalidated?.[q.spotify_track_id ?? ""] ?? false, // D-623
                recordMode: isCurrent ? (s?.current?.waveform_record_mode ?? null) : null,
                // B2: while the current song records, coverage follows the play frontier
                recordingActive: isCurrent && isRecordingActive(s?.current ?? null),
                blocksCollected: isCurrent ? (s?.current?.waveform_blocks_collected ?? null) : null,
              });
              // B4: removed entries have position null -> key and testids fall back to the song id
              const rowKey = q.position ?? `removed-${q.song_id}`;
              return (
                <QueueSongCard
                  key={rowKey}
                  item={q}
                  isCurrent={isCurrent}
                  progressMs={isCurrent && s.current ? progressMs : 0}
                  engrave={isCurrent && s.current ? engrave : null}
                  wipeOutWidthPct={exitingBar && exitingBar.position === q.position ? exitingBar.widthPct : null}
                  onCoverClick={openDetailCb}
                  showWaveform={waveformMode !== "off"}
                  waveform={wf?.values ?? null}
                  waveformLoading={wfLoading}
                  waveformTotalBlocks={wf?.totalBlocks}
                  waveformLive={isCurrent && liveTrackId === q.spotify_track_id}
                  waveformBpm={wfBpm}
                  waveformKey={wfKey}
                  // D-575/D-579: coverage circle per card (replaces the D-536 complete
                  // marker) - stored/expected blocks from the effectively stored wave;
                  // completes map as the done fallback; pulse while recording
                  waveformCoverage={cov.coverage}
                  waveformCoverageDone={cov.done}
                  waveformCoverageInvalidated={cov.invalidated}
                  waveformCoveragePulsing={cov.pulsing}
                  waveformEnergy={wfEnergy}
                  waveformFlags={wf?.flags ?? null}
                  featuresVisible={featuresVisible}
                  // D-544: badges pulse only while the current song records in initial/full_revalidation
                  waveformPulse={
                    isCurrent &&
                    (s?.current?.waveform_record_mode === "initial" || s?.current?.waveform_record_mode === "full_revalidation")
                  }
                  trailing={q.position != null ? trailingByPos.get(q.position) : undefined}
                  testIds={
                    q.position != null
                      ? (testIdsByPos.get(q.position) ?? { row: `queue-item-${q.position}`, cover: `cover-${q.position}`, progress: `queue-progress-${q.position}`, bar: "progress-bar" })
                      : { row: `queue-item-removed-${q.song_id}`, cover: `cover-removed-${q.song_id}`, progress: `queue-progress-removed-${q.song_id}`, bar: "progress-bar" }
                  }
                />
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
        {/* block 7 + E7: charts stacked vertically, shared component (same data source
            and representation as the monitoring page), testids chart-public-* unchanged */}
        <div className="mt-3">
          <StatsCharts data={charts.data} prefix="chart-public" />
        </div>
      </Card>

      <footer className="flex gap-3">
        <SpotifyAttribution />
      </footer>

      {/* D-446: song detail dialog (public home only) */}
      {detail && <SongDetailDialog song={detail} onClose={() => setDetail(null)} />}
    </div>
  );
}
