// PLG-ANF-009: admin tab "Plugins" - list, upload (zip), enable/disable, version pin,
// delete, push to a daemon device, plugin logs. German UI texts.
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import { Button, Card, Input } from "../../components/ui";

interface PluginEntry {
  id: string;
  name: string;
  version: string | null;
  kind: string | null;
  targets: string[];
  enabled: boolean;
  signed: boolean;
  pin_version: string | null;
  loaded?: boolean;
  restart_required?: boolean;
  config?: Record<string, unknown>;
}

interface DeviceItem {
  id: number;
  name: string;
  listener_address: string | null;
}

export function PluginsAdmin() {
  const queryClient = useQueryClient();
  const plugins = usePollingQuery<{ plugins: PluginEntry[] }>(["admin-plugins"], "/api/admin/plugins/");
  const devices = useQuery<{ devices: DeviceItem[] }>({ queryKey: ["admin-devices"], queryFn: () => api.get("/api/admin/devices"), retry: false });
  const [message, setMessage] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [logFor, setLogFor] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["admin-plugins"] });

  const upload = useMutation({
    mutationFn: async (file: File) => {
      const form = new FormData();
      form.append("file", file);
      return apiFetchPluginsUpload(form);
    },
    onSuccess: () => {
      setMessage("Plugin hochgeladen");
      refresh();
    },
    onError: (e: any) => setMessage(e.message),
    onSettled: () => setUploading(false),
  });

  const update = useMutation({
    mutationFn: ({ id, body }: { id: string; body: unknown }) => api.put(`/api/admin/plugins/${id}`, body),
    onSuccess: () => refresh(),
    onError: (e: any) => setMessage(e.message),
  });

  const remove = useMutation({
    mutationFn: (id: string) => api.del(`/api/admin/plugins/${id}`),
    onSuccess: () => refresh(),
    onError: (e: any) => setMessage(e.message),
  });

  const push = useMutation({
    mutationFn: ({ id, deviceId }: { id: string; deviceId: number }) => api.post(`/api/admin/plugins/${id}/push/${deviceId}`, {}),
    onSuccess: () => setMessage("Plugin an Daemon gesendet"),
    onError: (e: any) => setMessage(e.message),
  });

  const logs = useQuery<{ entries: { ts: string; level: string; message: string }[] }>({
    queryKey: ["admin-plugin-logs", logFor],
    queryFn: () => api.get(`/api/admin/plugins/${logFor}/logs`),
    enabled: logFor !== null,
    retry: false,
  });

  const list = plugins.data?.plugins ?? [];

  return (
    <div className="space-y-4" data-testid="plugins-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Plugin hochladen</h2>
        <div className="flex flex-wrap items-center gap-2">
          <input
            ref={fileRef}
            type="file"
            accept=".zip"
            className="text-sm"
            data-testid="plugin-upload-input"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) {
                setUploading(true);
                upload.mutate(f);
              }
            }}
          />
          {uploading && <span className="text-sm text-neutral-400">lädt…</span>}
        </div>
        {message && <div className="mt-2 text-sm text-emerald-400" data-testid="plugins-message">{message}</div>}
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Installierte Plugins</h2>
        {list.length === 0 && <div className="text-sm text-neutral-400" data-testid="plugins-empty">Keine Plugins installiert.</div>}
        <div className="space-y-3">
          {list.map((p) => (
            <div key={p.id} className="rounded border border-neutral-800 p-3" data-testid={`plugin-row-${p.id}`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold" data-testid={`plugin-name-${p.id}`}>{p.name}</span>
                <span className="text-sm text-neutral-400">{p.version ?? "—"} · {p.kind ?? "—"}</span>
                <span className={`text-xs ${p.enabled ? "text-emerald-400" : "text-neutral-500"}`} data-testid={`plugin-enabled-${p.id}`}>
                  {p.enabled ? "aktiv" : "deaktiviert"}
                </span>
                <span className="text-xs text-neutral-400" data-testid={`plugin-signed-${p.id}`}>{p.signed ? "signiert" : "unsigniert"}</span>
                {p.loaded !== undefined && (
                  <span className="text-xs text-neutral-400" data-testid={`plugin-loaded-${p.id}`}>{p.loaded ? "geladen" : "nicht geladen"}</span>
                )}
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <Button
                  variant={p.enabled ? "ghost" : "primary"}
                  testId={`plugin-toggle-${p.id}`}
                  onClick={() => update.mutate({ id: p.id, body: { enabled: !p.enabled } })}
                >
                  {p.enabled ? "Deaktivieren" : "Aktivieren"}
                </Button>
                <Input
                  placeholder="Version pinnen (z. B. 1.0.0)"
                  defaultValue={p.pin_version ?? ""}
                  className="w-44"
                  data-testid={`plugin-pin-${p.id}`}
                />
                <Button
                  variant="ghost"
                  testId={`plugin-pin-set-${p.id}`}
                  onClick={() => {
                    const v = (document.querySelector(`[data-testid="plugin-pin-${p.id}"]`) as HTMLInputElement)?.value ?? "";
                    update.mutate({ id: p.id, body: { pin_version: v || null } });
                  }}
                >
                  Pin setzen
                </Button>
                <Button variant="ghost" testId={`plugin-logs-${p.id}`} onClick={() => setLogFor(logFor === p.id ? null : p.id)}>
                  Log
                </Button>
                <Button variant="dangerSoft" testId={`plugin-delete-${p.id}`} onClick={() => remove.mutate(p.id)}>
                  Löschen
                </Button>
              </div>
              {(devices.data?.devices ?? []).length > 0 && (
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <span className="text-sm text-neutral-400">An Daemon pushen:</span>
                  {(devices.data?.devices ?? []).map((d) => (
                    <Button
                      key={d.id}
                      variant="ghost"
                      testId={`plugin-push-${p.id}-${d.id}`}
                      disabled={!d.listener_address}
                      onClick={() => push.mutate({ id: p.id, deviceId: d.id })}
                    >
                      {d.name}
                    </Button>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      </Card>

      {logFor && (
        <Card>
          <h2 className="mb-2 text-lg font-semibold">Log: {logFor}</h2>
          <div className="max-h-64 space-y-1 overflow-auto text-xs" data-testid="plugin-logs">
            {(logs.data?.entries ?? []).map((e, i) => (
              <div key={i} className={e.level === "ERROR" ? "text-red-400" : e.level === "WARNING" ? "text-amber-400" : "text-neutral-300"}>
                {e.ts} {e.level} {e.message}
              </div>
            ))}
          </div>
        </Card>
      )}
    </div>
  );
}

async function apiFetchPluginsUpload(form: FormData) {
  const response = await fetch("/api/admin/plugins/", { method: "POST", credentials: "same-origin", body: form });
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const err = body?.error ?? { code: "http_error", message: `HTTP ${response.status}` };
    throw Object.assign(new Error(err.message), { status: response.status, code: err.code });
  }
  return body;
}
