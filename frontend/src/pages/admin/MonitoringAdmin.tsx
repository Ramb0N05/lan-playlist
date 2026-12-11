// ANF-076..079: monitoring with action groups "Web API" and "Daemon", both volume axes, device dropdown, token status.
import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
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
  const [webVolume, setWebVolume] = useState(50);
  const [daemonVolume, setDaemonVolume] = useState(50);
  const [volumeChannel, setVolumeChannel] = useState<"webapi" | "daemon_os" | "daemon_spotify">("webapi");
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

  // keep the Web API volume slider in sync with the actual playback volume
  useEffect(() => {
    const v = m?.watchdog?.volume_percent ?? m?.watchdog?.volume_percent;
    const vol = (m as any)?.watchdog?.volume_percent;
    if (typeof vol === "number") setWebVolume(vol);
  }, [m?.watchdog?.volume_percent]);

  return (
    <div className="space-y-4" data-testid="monitoring-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Monitoring</h2>
        <div className="space-y-1 text-sm" data-testid="monitoring-status">
          <div>Letzter Daemon-Report: {device?.last_seen ? new Date(device.last_seen).toLocaleString("de-DE") : "–"}</div>
          <div data-testid="monitoring-current-track">
            {/* MOD-200: title/artist only from the merged playback state, never a raw track id */}
            Aktuell gespielt: {m?.current_track?.title ? `${m.current_track.title} – ${m.current_track.artist}` : "Zurzeit läuft kein Song"}
            {(m?.watchdog as any)?.active_device_name && (
              <span data-testid="monitoring-device-name"> · auf „{(m?.watchdog as any).active_device_name}“</span>
            )}
          </div>
          {(m?.watchdog as any)?.foreign_context && (
            <div className="text-amber-400" data-testid="monitoring-foreign-context">
              Hinweis: fremde Playlist aktiv (nicht die Veranstaltungs-Playlist).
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
        <div className="grid gap-4 md:grid-cols-2">
          <div data-testid="actions-webapi" className={webApiOnline ? "" : "opacity-40"}>
            <h3 className="mb-1 font-semibold">Web API</h3>
            <div className="flex flex-wrap gap-1">
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/play", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-play">Play</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/pause", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-pause">Pause</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/start_playlist", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-start">Playlist starten</Button>
              <Button onClick={() => run.mutate({ path: "/api/admin/playback/webapi/next", body: { args: { device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } })} disabled={!webApiOnline} testId="webapi-next">Skip</Button>
            </div>
            <div className="mt-2">
              <label className="text-sm" htmlFor="volume-channel">Lautstärke-Kanal:</label>
              <Select
                id="volume-channel"
                value={volumeChannel}
                onChange={(e) => setVolumeChannel(e.target.value as typeof volumeChannel)}
                data-testid="volume-channel"
              >
                <option value="webapi">Web API (Spotify-Connect)</option>
                <option value="daemon_os">Daemon – OS-Lautstärke</option>
                <option value="daemon_spotify">Daemon – Spotify-intern</option>
              </Select>
            </div>
            <div className="mt-2">
              <label className="text-sm">Lautstärke ({volumeChannel === "webapi" ? "Web-API-Achse / Spotify-Connect" : volumeChannel === "daemon_os" ? "Daemon-Achse / OS-Mixer" : "Daemon-Achse / Spotify-intern"}): {volumeChannel === "webapi" ? webVolume : daemonVolume} %</label>
              <input
                type="range" min={0} max={100} value={volumeChannel === "webapi" ? webVolume : daemonVolume}
                data-testid="volume-webapi"
                onChange={(e) => (volumeChannel === "webapi" ? setWebVolume : setDaemonVolume)(Number(e.target.value))}
                onMouseUp={() => {
                  if (volumeChannel === "webapi") {
                    run.mutate({ path: "/api/admin/playback/webapi/volume", body: { args: { percent: webVolume, device_id: (m?.watchdog as any)?.active_device_id ?? undefined } } });
                  } else {
                    run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/${volumeChannel === "daemon_os" ? "volume" : "spotify_volume"}`, body: { args: { percent: daemonVolume } } });
                  }
                }}
                disabled={volumeChannel !== "webapi" && !daemonOnline}
                className="w-full"
              />
            </div>
          </div>
          <div data-testid="actions-daemon" className={daemonOnline ? "" : "opacity-40"}>
            <h3 className="mb-1 font-semibold">Daemon</h3>
            <div className="flex flex-wrap gap-1">
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/play` })} disabled={!daemonOnline} testId="daemon-play">Play</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/pause` })} disabled={!daemonOnline} testId="daemon-pause">Pause</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/open_playlist`, body: { args: { playlist_uri: "spotify:playlist:x" } } })} disabled={!daemonOnline} testId="daemon-open">Playlist öffnen</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/client_start` })} disabled={!daemonOnline} testId="daemon-client-start">Client starten</Button>
              <Button onClick={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/client_restart` })} disabled={!daemonOnline} testId="daemon-client-restart">Client neu starten</Button>
            </div>
            <div className="mt-2">
              <input
                type="range" min={0} max={100} value={daemonVolume}
                data-testid="volume-daemon"
                onChange={(e) => setDaemonVolume(Number(e.target.value))}
                onMouseUp={() => run.mutate({ path: `/api/admin/playback/daemon/${device?.id}/${volumeChannel === "daemon_spotify" ? "spotify_volume" : "volume"}`, body: { args: { percent: daemonVolume } } })}
                disabled={!daemonOnline}
                className="w-full"
              />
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
