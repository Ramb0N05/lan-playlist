// ANF-076..079: monitoring with action groups "Web API" and "Daemon", both volume axes, device dropdown, token status.
import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery, useTrackProgress } from "../../hooks/polling";
import type { MonitoringStatus } from "../../api/types";
import { Button, Card, Select, formatDuration } from "../../components/ui";
import { copyText } from "../../lib/clipboard";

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
  const status = usePollingQuery<MonitoringStatus>(["monitoring"], "/api/admin/playback/status");
  const devices = usePollingQuery<{ devices: DeviceItem[] }>(["admin-devices"], "/api/admin/devices");
  type VolumeChannel = "webapi" | "daemon_os" | "daemon_spotify";
  const [volumeChannel, setVolumeChannel] = useState<VolumeChannel>("webapi");
  // MOD-210/MOD-320: exactly one slider, one remembered value per channel; switching the
  // channel shows that channel's last value without firing a request
  const [volumeValues, setVolumeValues] = useState<Record<VolumeChannel, number>>({ webapi: 50, daemon_os: 50, daemon_spotify: 50 });
  const [selectedDevice, setSelectedDevice] = useState("");
  const [message, setMessage] = useState<string | null>(null);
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

  // MOD-354: local 1 s interpolation of the current song position (frozen while paused)
  const trackProgress = useTrackProgress(
    m?.current_track?.title
      ? {
          position_ms: m.current_track.position_ms ?? null,
          is_playing: !!m.current_track.is_playing,
          duration_ms: m.current_track.duration_ms ?? 0,
        }
      : null
  );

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
        <h2 className="mb-2 text-lg font-semibold">Monitoring</h2>
        <div className="space-y-1 text-sm" data-testid="monitoring-status">
          <div>Letzter Daemon-Report: {device?.last_seen ? new Date(device.last_seen).toLocaleString("de-DE") : "–"}</div>
          <div data-testid="monitoring-current-track">
            {/* MOD-200: title/artist only from the merged playback state, never a raw track id */}
            Aktuell gespielt: {m?.current_track?.title ? `${m.current_track.title} – ${m.current_track.artist}` : "Zurzeit läuft kein Song"}
            {m?.current_track?.title && (
              <span data-testid="monitoring-progress">
                {" · "}
                {formatDuration(trackProgress)} von {formatDuration(m.current_track.duration_ms ?? 0)}
              </span>
            )}
            {(m?.watchdog as any)?.active_device_name && (
              <span data-testid="monitoring-device-name"> · auf „{(m?.watchdog as any).active_device_name}“</span>
            )}
          </div>
          {m?.current_track?.title && (
            <div data-testid="playback-source" className="text-xs text-gray-400">
              {/* MOD-355: source hint lives on the monitoring page only */}
              Quelle: {m.current_track.source === "daemon" ? "Daemon" : "Web API"}
              {m.current_track.observed_at ? ` · beobachtet um ${new Date(m.current_track.observed_at).toLocaleTimeString("de-DE")}` : ""}
              {m.watchdog?.ts ? ` · letzter Web-API-Abruf ${new Date(m.watchdog.ts).toLocaleTimeString("de-DE")}` : ""}
            </div>
          )}
          {(m?.watchdog as any)?.foreign_context && (
            <div className="text-amber-400" data-testid="monitoring-foreign-context">
              Hinweis: fremde Playlist aktiv (nicht die Veranstaltungs-Playlist).
            </div>
          )}
          {m?.current_track?.title && m.current_track.in_queue === false && (
            <div className="text-amber-400" data-testid="monitoring-manual-queue">
              Hinweis: Der aktuelle Song ist nicht in der Veranstaltungs-Warteschlange (z. B. manuell über den Spotify-Client eingereiht).
            </div>
          )}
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
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Aktionen</h2>
        {/* MOD-320: the volume block is its own full-width block above both action groups */}
        <div className="mb-4 flex flex-wrap items-end gap-4" data-testid="volume-control">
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
        <div className="grid gap-4 md:grid-cols-2">
          <div data-testid="actions-webapi" className={webApiOnline ? "" : "opacity-40"}>
            <h3 className="mb-1 font-semibold">Web API</h3>
            <div className="flex flex-wrap gap-1">
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/play", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-play">Play</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/pause", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-pause">Pause</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/start_playlist", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-start">Playlist starten</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/next", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-next">Skip</Button>
            </div>
          </div>
          <div data-testid="actions-daemon" className={daemonOnline ? "" : "opacity-40"}>
            <h3 className="mb-1 font-semibold">Daemon</h3>
            <div className="flex flex-wrap gap-1">
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/play` })} disabled={!daemonOnline} testId="daemon-play">Play</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/pause` })} disabled={!daemonOnline} testId="daemon-pause">Pause</Button>
              {/* MOD-351: no URI from the frontend - the backend resolves the active event's playlist */}
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/open_playlist` })} disabled={!daemonOnline} testId="daemon-open">Playlist starten</Button>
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
                  {d.name} (ID {d.id}) – {d.last_seen ? `zuletzt gesehen ${new Date(d.last_seen).toLocaleString("de-DE")}` : "noch kein Heartbeat"}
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
        <div className="flex items-center gap-2" data-testid="device-dropdown-box">
          <Select
            value={selectedDevice || device?.default_device || ""}
            onChange={(e) => setSelectedDevice(e.target.value)}
            data-testid="device-dropdown"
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
    </div>
  );
}
