// ANF-076..079: monitoring with action groups "Web API" and "Daemon", both volume axes, device dropdown, token status.
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { STATUS_POLL_INTERVAL_MS, usePollingQuery, useTrackProgress } from "../../hooks/polling";
import type { MonitoringStatus } from "../../api/types";
import { Button, Card, Select, formatDuration } from "../../components/ui";
import { CurrentSongLine, QueueStateHint } from "../../components/CurrentSong";
import { ResetSourceAttribution } from "../../components/Attribution";
import { SquareCover } from "../../components/SquareCover";
import { SongDetailDialog, type SongDetail } from "../../components/SongDetailDialog";
import { StatsCharts, type StatsChartData } from "../../components/StatsCharts";
import { copyText } from "../../lib/clipboard";
import { resetModeLabel } from "../../lib/resetModes";
import { formatDateTime } from "../../lib/datetime";

interface DeviceItem {
  id: number;
  name: string;
  last_seen: string | null;
  spotify_process_status: string | null;
  listener_address: string | null;
  restart_on_exit: boolean;
}

export function MonitoringAdmin() {
  const queryClient = useQueryClient();
  // MOD-363: same 2 s poll as the public page (progress itself ticks locally every second, D-483)
  const status = usePollingQuery<MonitoringStatus>(["monitoring"], "/api/admin/playback/status", { refetchInterval: STATUS_POLL_INTERVAL_MS });
  const devices = usePollingQuery<{ devices: DeviceItem[] }>(["admin-devices"], "/api/admin/devices");
  // E7: same charts data source as the public home (shared query cache) - the
  // monitoring card renders exact copies of all four public charts
  const charts = usePollingQuery<StatsChartData>(["public-charts"], "/api/public/stats/charts");
  type VolumeChannel = "webapi" | "daemon_os" | "daemon_spotify";
  const [volumeChannel, setVolumeChannel] = useState<VolumeChannel>("webapi");
  // MOD-210/MOD-320: exactly one slider, one remembered value per channel; switching the
  // channel shows that channel's last value without firing a request
  const [volumeValues, setVolumeValues] = useState<Record<VolumeChannel, number>>({ webapi: 50, daemon_os: 50, daemon_spotify: 50 });
  const [selectedDevice, setSelectedDevice] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  // D-458: song detail dialog from the large monitoring cover (monitoring-cover-large);
  // without a song_id (DB-foreign current song) the dialog shows the base fields only
  const [detail, setDetail] = useState<SongDetail | null>(null);
  const openCurrentDetail = () => {
    const t = m?.current_track;
    if (!t?.title) return;
    setDetail({
      song_id: t.song_id ?? null,
      position: t.position ?? 0,
      title: t.title,
      artist: t.artist ?? "",
      duration_ms: t.duration_ms ?? 0,
      added_by: t.added_by ?? null,
      added_by_role: t.added_by_role ?? null,
      added_by_role_display_name: t.added_by_role_display_name ?? null,
      default_role: t.default_role ?? null,
      privileged: !!t.privileged,
      added_at: null,
      spotify_track_id: t.id,
      cover_url: t.cover_url_large || t.cover_url_300 || t.cover_url,
    });
  };
  const [newDeviceName, setNewDeviceName] = useState("");
  const [newToken, setNewToken] = useState<string | null>(null);
  const [tokenCopied, setTokenCopied] = useState(false);

  const run = useMutation({
    mutationFn: async ({ path, body }: { path: string; body?: unknown }) => {
      const result: any = await api.post(path, body);
      if (result && result.ok === false) {
        throw Object.assign(new Error(result.error?.message || "Aktion fehlgeschlagen"), { code: result.error?.code });
      }
      return result;
    },
    onSuccess: (data: any) => {
      queryClient.invalidateQueries({ queryKey: ["monitoring"] });
      setMessage(data?.state?.action ? `Aktion „${data.state.action}“ ausgeführt.` : "Aktion ausgeführt.");
    },
    onError: (e: any) => setMessage(e.message),
  });

  const registerDevice = useMutation({
    mutationFn: (body: { name: string }) => api.post("/api/admin/devices", body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-devices"] });
      setNewDeviceName("");
    },
    onError: (e: any) => setMessage(e.message),
  });

  const rotateToken = useMutation({
    mutationFn: (deviceId: number) => api.put<{ device_token: string }>(`/api/admin/devices/${deviceId}/token`),
    onSuccess: (data) => {
      // plaintext token is shown exactly once (ANF-080)
      setNewToken(data.device_token);
      queryClient.invalidateQueries({ queryKey: ["admin-devices"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  const m = status.data;
  const device = m?.devices?.[0];
  const daemonOnline = !!device?.last_seen;
  const webApiOnline = !!m?.spotify_accounts?.playback; // token refresh happens server-side on expiry

  // D-102: shuffle/loop display - fresh daemon value wins, Web API is the fallback;
  // null from both -> "-" without a source suffix
  const sl = m?.shuffle_loop;
  const shuffleVal = sl?.daemon?.shuffle !== null && sl?.daemon?.shuffle !== undefined ? sl.daemon.shuffle : sl?.web_api?.shuffle ?? null;
  const shuffleSrc = sl?.daemon?.shuffle !== null && sl?.daemon?.shuffle !== undefined ? "Daemon" : sl?.web_api?.shuffle != null ? "Web API" : null;
  const loopVal = sl?.daemon?.loop ?? sl?.web_api?.loop ?? null;
  const loopSrc = sl?.daemon?.loop != null ? "Daemon" : sl?.web_api?.loop != null ? "Web API" : null;
  const loopLabel = (v: string | null) => (v === "track" ? "Titel wiederholen" : v === "playlist" ? "Playlist wiederholen" : "Aus");

  // D-103: shuffle toggle + repeat cycle (off -> track -> context) for both channels
  const shuffleOn = shuffleVal === true;
  const currentLoop = (loopVal ?? "off") as string;
  const REPEAT_CYCLE = ["off", "track", "context"];
  const nextRepeatWeb = REPEAT_CYCLE[(REPEAT_CYCLE.indexOf(currentLoop === "playlist" ? "context" : currentLoop) + 1) % REPEAT_CYCLE.length];
  const nextLoopDaemonRaw = REPEAT_CYCLE[(REPEAT_CYCLE.indexOf(currentLoop === "playlist" ? "context" : currentLoop) + 1) % REPEAT_CYCLE.length];
  const nextLoopDaemon = nextLoopDaemonRaw === "context" ? "playlist" : nextLoopDaemonRaw; // daemon vocabulary uses "playlist"
  const loopLabelTarget = (v: string) => (v === "track" ? "Titel wiederholen" : v === "context" || v === "playlist" ? "Playlist wiederholen" : "Aus");

  const toggleAutoDisable = useMutation({
    mutationFn: (enabled: boolean) => api.put("/api/admin/playback/auto-disable-shuffle", { enabled }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["monitoring"] }),
    onError: (e: any) => setMessage(e.message),
  });

  // keep the Web API channel value in sync with the actual playback volume (initializing only)
  useEffect(() => {
    const vol = m?.watchdog?.volume_percent;
    if (typeof vol === "number") setVolumeValues((v) => ({ ...v, webapi: vol }));
  }, [m?.watchdog?.volume_percent]);

  // MOD-350: initialize the slider from the real daemon volume when a daemon channel
  // is selected - read-only get_volume/get_device_volume, never a set request
  useEffect(() => {
    if (volumeChannel === "webapi") return; // webapi comes from watchdog.volume_percent above
    if (!daemonOnline || !device?.id) return;
    const cmd = volumeChannel === "daemon_spotify" ? "get_volume" : "get_device_volume";
    let cancelled = false;
    api
      .post(`/api/admin/playback/daemon/${device.id}/${cmd}`, {})
      .then((res: any) => {
        const pct = res?.state?.percent ?? res?.percent;
        if (!cancelled && typeof pct === "number") setVolumeValues((v) => ({ ...v, [volumeChannel]: pct }));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [volumeChannel, daemonOnline, device?.id]);

  // MOD-363: memoized progress source - a new object identity only on real data
  // updates, so receivedAt (and with it the interpolation start) is not reset per render
  const progressSource = useMemo(
    () =>
      m?.current_track?.title
        ? {
            position_ms: m.current_track.position_ms ?? null,
            is_playing: !!m.current_track.is_playing,
            duration_ms: m.current_track.duration_ms ?? 0,
          }
        : null,
    [m?.current_track?.title, m?.current_track?.position_ms, m?.current_track?.is_playing, m?.current_track?.duration_ms]
  );

  // MOD-354: local 1 s interpolation of the current song position (frozen while paused)
  const trackProgress = useTrackProgress(progressSource);

  // MOD-363: one-shot refetch at the expected song end (same pattern as the public page)
  useEffect(() => {
    const ct = m?.current_track;
    if (!ct?.title || !ct.is_playing || !ct.duration_ms || ct.duration_ms <= 0) return;
    const remaining = ct.duration_ms - (ct.position_ms ?? 0);
    if (remaining <= 0) return;
    const id = setTimeout(() => status.refetch(), Math.min(remaining, 30_000));
    return () => clearTimeout(id);
  }, [m?.current_track?.title, m?.current_track?.position_ms, m?.current_track?.is_playing, m?.current_track?.duration_ms, status]);

  // MOD-320: the slider controls immediately on every value change (mouse drag,
  // keyboard arrows, touch) via onChange. Coalescing: the first change sends at
  // once, further changes inside a 150 ms window are merged to the latest value
  // and the final value is guaranteed to be sent within at most 150 ms.
  const VOLUME_COALESCE_MS = 150;
  const lastVolumeSentRef = useRef(0);
  const volumePendingRef = useRef<{ channel: VolumeChannel; percent: number } | null>(null);
  const volumeTimerRef = useRef<number | undefined>(undefined);

  const sendVolume = (channel: VolumeChannel, percent: number) => {
    if (channel === "webapi") {
      run.mutate({ path: "/api/admin/playback/webapi/volume", body: { args: { percent, device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } });
    } else {
      // MOD-310: daemon_spotify -> daemon command "volume" (Spotify sink-input / per-app session),
      // daemon_os -> daemon command "device_volume" (default output device)
      run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/${channel === "daemon_spotify" ? "volume" : "device_volume"}`, body: { args: { percent } } });
    }
  };

  const flushVolume = () => {
    volumeTimerRef.current = undefined;
    const pending = volumePendingRef.current;
    volumePendingRef.current = null;
    if (pending) {
      lastVolumeSentRef.current = Date.now();
      sendVolume(pending.channel, pending.percent);
    }
  };

  const handleVolumeChange = (value: number) => {
    const channel = volumeChannel;
    setVolumeValues((v) => ({ ...v, [channel]: value }));
    const now = Date.now();
    if (now - lastVolumeSentRef.current >= VOLUME_COALESCE_MS) {
      lastVolumeSentRef.current = now;
      sendVolume(channel, value);
    } else {
      volumePendingRef.current = { channel, percent: value };
      if (volumeTimerRef.current === undefined) {
        volumeTimerRef.current = window.setTimeout(flushVolume, VOLUME_COALESCE_MS - (now - lastVolumeSentRef.current));
      }
    }
  };

  useEffect(() => () => {
    if (volumeTimerRef.current !== undefined) window.clearTimeout(volumeTimerRef.current);
  }, []);

  const volumeDisabled = volumeChannel === "webapi" ? !webApiOnline : !daemonOnline;

  return (
    <div className="space-y-4" data-testid="monitoring-admin">
      <Card>
        {/* C3/C4: heading lives in the left content column; desktop (md+) the large
            square cover is the right column spanning the full card inner height;
            mobile the cover is its own square row below the content */}
        <div className="flex flex-col gap-2 md:flex-row md:items-start">
        <div className="min-w-0 flex-1 space-y-1 text-sm" data-testid="monitoring-status">
          <h2 className="mb-2 text-lg font-semibold">Monitoring</h2>
          <div>Letzter Daemon-Report: {device?.last_seen ? formatDateTime(device.last_seen) : "–"}</div>
          {/* D-443: identical reset line as on the public page (no line without an active event) */}
          {m?.sunrise_source != null && (
            <div>
              Nächster Reset: {m.next_reset_ts ? formatDateTime(m.next_reset_ts) : "–"}
              <ResetSourceAttribution label={resetModeLabel(m.sunrise_source)} />
            </div>
          )}
          <div data-testid="monitoring-current-track">
            {/* MOD-365: shared line, identical to the public page (MOD-200: never a raw track id) */}
            <CurrentSongLine
              title={m?.current_track?.title ?? null}
              artist={m?.current_track?.artist ?? null}
              addedBy={m?.current_track?.added_by ?? null}
              isPlaying={!!m?.current_track?.is_playing}
              paused={!m?.current_track?.is_playing && !!m?.current_track?.title}
              progressMs={trackProgress}
              durationMs={m?.current_track?.duration_ms ?? 0}
              deviceName={(m?.watchdog as any)?.active_device_name ?? null}
              progressTestId="monitoring-progress"
              deviceTestId="monitoring-device-name"
              // D-466: same badge logic as the public current-song line; device name stays (D-448)
              privileged={!!m?.current_track?.privileged}
              addedByRole={m?.current_track?.added_by_role ?? null}
              addedByRoleDisplayName={m?.current_track?.added_by_role_display_name ?? null}
              defaultRole={m?.current_track?.default_role ?? null}
              roleBadgeTestId="role-badge-current-track"
              privilegedBadgeTestId="privileged-badge-current-track"
            />
          </div>
          {m?.current_track?.title && (
            <div data-testid="playback-source" className="text-xs text-gray-400">
              {/* MOD-355: source hint lives on the monitoring page only */}
              Quelle: {m.current_track.source === "daemon" ? "Daemon" : "Web API"}
              {m.current_track.observed_at ? ` · beobachtet um ${new Date(m.current_track.observed_at).toLocaleTimeString("de-DE")}` : ""}
              {m.watchdog?.ts ? ` · letzter Web-API-Abruf ${new Date(m.watchdog.ts).toLocaleTimeString("de-DE")}` : ""}
            </div>
          )}
          {/* D-102: client shuffle/loop with source suffix like the Quelle line */}
          <div className="flex gap-2" data-testid="monitoring-shuffle">
            <span>Shuffle: {shuffleVal === null ? "-" : shuffleVal ? "An" : "Aus"}</span>
            {shuffleSrc && <span className="text-xs text-gray-400">({shuffleSrc})</span>}
          </div>
          <div className="flex gap-2" data-testid="monitoring-loop">
            <span>Loop: {loopVal === null ? "-" : loopLabel(loopVal)}</span>
            {loopSrc && <span className="text-xs text-gray-400">({loopSrc})</span>}
          </div>
          {/* MOD-364: same queue-state hint logic as the public page */}
          <QueueStateHint state={m?.current_track?.queue_state} hasTrack={!!m?.current_track?.title} />
          <div>Spotify-Prozess: {device?.spotify_process_status ?? "unbekannt"}</div>
          <div data-testid="monitoring-playing">Wiedergabe läuft: {m?.current_track?.is_playing ? "ja" : "nein"}</div>
          {m?.watchdog?.warnings?.length ? (
            <ul className="text-amber-400" data-testid="watchdog-warnings">
              {m.watchdog.warnings.map((w, i) => (
                <li key={i}>{w.message}</li>
              ))}
            </ul>
          ) : (
            <div className="text-emerald-400">Keine Abweichungen.</div>
          )}
        </div>
        {m?.current_track?.title && (m.current_track.cover_url_large || m.current_track.cover_url_300 || m.current_track.cover_url) && (
          // C3/C11: large square cover (300x300 source preferred); no placeholder without a song
          // D-458: clicking it opens the song detail dialog
          <SquareCover src={m.current_track.cover_url_large || m.current_track.cover_url_300 || m.current_track.cover_url || ""} testId="monitoring-cover-large" onClick={openCurrentDetail} />
        )}
        </div>
      </Card>

      {/* E7: one shared chart card with exact copies of all public-home charts */}
      <Card testId="monitoring-charts">
        <h2 className="mb-2 text-lg font-semibold">Diagramme</h2>
        <StatsCharts data={charts.data} prefix="chart-monitoring" />
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Aktionen</h2>
        {/* MOD-320: the volume block is its own full-width block above both action groups */}
        <div className="mb-4 flex flex-wrap items-end gap-2" data-testid="volume-control">
          <div>
            <label className="text-sm" htmlFor="volume-channel">Lautstärke-Kanal:</label>
            <Select
              id="volume-channel"
              value={volumeChannel}
              onChange={(e) => setVolumeChannel(e.target.value as VolumeChannel)}
              data-testid="volume-channel"
            >
              <option value="webapi">Web API (Spotify-Connect)</option>
              <option value="daemon_os">Daemon – Audiogerät</option>
              <option value="daemon_spotify">Daemon – Spotify</option>
            </Select>
          </div>
          <div className="min-w-64 flex-1">
            {/* MOD-320: exactly one volume slider, bound to the selected channel, fires on every change */}
            <label className="text-sm" htmlFor="volume-slider">
              Lautstärke ({volumeChannel === "webapi" ? "Web-API-Achse / Spotify-Connect" : volumeChannel === "daemon_os" ? "Daemon-Achse / Audiogerät" : "Daemon-Achse / Spotify"}): {volumeValues[volumeChannel]} %
            </label>
            <input
              id="volume-slider"
              type="range" min={0} max={100} value={volumeValues[volumeChannel]}
              data-testid="volume-slider"
              onChange={(e) => handleVolumeChange(Number(e.target.value))}
              disabled={volumeDisabled}
              className="w-full"
            />
          </div>
        </div>
        {/* E7: the auto-disable checkbox sits under the volume block, above both
            action groups, with doubled vertical spacing to the groups */}
        <label className="mb-8 flex items-center gap-2 text-sm" data-testid="auto-disable-shuffle-box">
          <input
            type="checkbox"
            data-testid="auto-disable-shuffle"
            checked={!!m?.auto_disable_shuffle}
            onChange={(e) => toggleAutoDisable.mutate(e.target.checked)}
            className="h-4 w-4 accent-emerald-500"
          />
          Shuffle automatisch deaktivieren
        </label>
        <div className="grid gap-2 md:grid-cols-2">
          <div data-testid="actions-webapi" className={webApiOnline ? "" : "opacity-40"}>
            <h3 className="mb-1 font-semibold">Web API</h3>
            <div className="flex flex-wrap gap-2">
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/play", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-play">Play</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/pause", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-pause">Pause</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/start_playlist", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-start">Playlist starten</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/next", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-next">Skip</Button>
              {/* D-103: shuffle toggle (label shows the current state, click flips it) */}
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/shuffle", body: { args: { state: !shuffleOn, device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-shuffle-toggle">
                Shuffle: {shuffleOn ? "An" : "Aus"}
              </Button>
              {/* D-103: repeat button cycling off -> track -> context; label shows the target state */}
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/repeat", body: { args: { state: nextRepeatWeb, device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-repeat">
                Loop: {loopLabelTarget(nextRepeatWeb)}
              </Button>
            </div>
          </div>
          <div data-testid="actions-daemon" className={daemonOnline ? "" : "opacity-40"}>
            <h3 className="mb-1 font-semibold">Daemon</h3>
            <div className="flex flex-wrap gap-2">
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/play` })} disabled={!daemonOnline} testId="daemon-play">Play</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/pause` })} disabled={!daemonOnline} testId="daemon-pause">Pause</Button>
              {/* MOD-351: no URI from the frontend - the backend resolves the active event's playlist */}
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/open_playlist` })} disabled={!daemonOnline} testId="daemon-open">Playlist starten</Button>
              {/* D-103: daemon-side skip + shuffle/loop equivalents, disabled when offline */}
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/next` })} disabled={!daemonOnline} testId="daemon-skip">Skip</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/set_shuffle`, body: { args: { state: !shuffleOn } } })} disabled={!daemonOnline} testId="daemon-shuffle-toggle">
                Shuffle: {shuffleOn ? "An" : "Aus"}
              </Button>
              {/* E7: the loop button comes before the client start/restart buttons */}
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/set_loop`, body: { args: { mode: nextLoopDaemon } } })} disabled={!daemonOnline} testId="daemon-repeat">
                Loop: {loopLabelTarget(nextLoopDaemon)}
              </Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/client_start` })} disabled={!daemonOnline} testId="daemon-client-start">Client starten</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/client_restart` })} disabled={!daemonOnline} testId="daemon-client-restart">Client neu starten</Button>
            </div>
          </div>
        </div>
        {message && <div className="mt-2 text-sm text-amber-400">{message}</div>}
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Device-Tokens</h2>
        <div className="space-y-2" data-testid="device-token-box">
          <div className="flex flex-wrap items-center gap-2">
            <input
              placeholder="Name des Wiedergabe-PCs"
              value={newDeviceName}
              onChange={(e) => setNewDeviceName(e.target.value)}
              data-testid="new-device-name"
              className="rounded border border-neutral-700 bg-neutral-950 px-2 py-1.5 text-sm text-neutral-100"
            />
            <Button onClick={() => registerDevice.mutate({ name: newDeviceName || "Wiedergabe-PC" })} testId="register-device">
              Gerät registrieren
            </Button>
          </div>
          <ul className="space-y-1 text-sm" data-testid="device-token-list">
            {devices.data?.devices?.map((d) => (
              <li key={d.id} className="flex items-center justify-between gap-2">
                <span>
                  {d.name} (ID {d.id}) · {d.last_seen ? `zuletzt gesehen ${formatDateTime(d.last_seen)}` : "noch kein Heartbeat"}
                </span>
                <Button variant="ghost" onClick={() => rotateToken.mutate(d.id)} testId={`rotate-token-${d.id}`}>
                  Token rotieren
                </Button>
              </li>
            ))}
          </ul>
          {newToken && (
            <div className="space-y-1" data-testid="new-token">
              <div className="text-xs text-amber-400">Neues Token – wird nur einmal angezeigt, jetzt kopieren (ANF-080):</div>
              <div className="flex items-center gap-2">
                <code className="break-all rounded bg-neutral-950 px-2 py-1 text-xs" data-testid="new-token-value">{newToken}</code>
                <Button
                  variant="ghost"
                  onClick={async () => {
                    const ok = await copyText(newToken);
                    setTokenCopied(ok);
                    if (ok) setTimeout(() => setTokenCopied(false), 2000);
                  }}
                  testId="copy-token"
                >
                  {tokenCopied ? "Kopiert!" : "Kopieren"}
                </Button>
              </div>
            </div>
          )}
        </div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Audiogeräte</h2>
        {/* T6: wraps on narrow screens - select max-w-full min-w-0, buttons move to their own line */}
        <div className="flex flex-wrap items-center gap-2" data-testid="device-dropdown-box">
          <Select
            value={selectedDevice || device?.default_device || ""}
            onChange={(e) => setSelectedDevice(e.target.value)}
            data-testid="device-dropdown"
            className="max-w-full min-w-0"
          >
            {device?.audio_devices?.length ? (
              device.audio_devices.map((d) => (
                <option key={d.id} value={d.id}>
                  {d.name} {d.is_default ? "(Standard)" : ""}
                </option>
              ))
            ) : (
              <option value="">Keine Geräte gemeldet</option>
            )}
          </Select>
          <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/list_devices` })} testId="device-refresh">
            Aktualisieren
          </Button>
          <Button
            onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/set_device`, body: { args: { device_id: selectedDevice } } })}
            disabled={!selectedDevice || !daemonOnline}
            testId="device-set"
          >
            Standardgerät setzen
          </Button>
        </div>
        <div className="mt-1 text-xs text-neutral-500">Das Wiedergabegerät wird nie automatisch gesetzt (ANF-079). Gesamtlaufzeit: {formatDuration(0)}</div>
      </Card>

      {/* D-458: song detail dialog from the large monitoring cover */}
      {detail && <SongDetailDialog song={detail} onClose={() => setDetail(null)} />}
    </div>
  );
}
