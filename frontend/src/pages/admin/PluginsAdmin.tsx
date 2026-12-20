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
  builtin?: boolean; // PLG-ANF-013: shipped read-only in the image, not removable/pinnable
  config?: Record<string, unknown>;
  config_defaults?: Record<string, unknown>;
  ui?: { flag?: string; color?: string; icon?: string; priority?: number };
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
  const [configFor, setConfigFor] = useState<string | null>(null);
  const [configDraft, setConfigDraft] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);
  const [fileName, setFileName] = useState<string | null>(null); // B8: chosen file name next to the upload button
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
    onSuccess: (data: any) => {
      const pushed = (data?.config_push ?? data?.enabled_push ?? []).filter((p: any) => p?.ok).length;
      if (data?.config_push) setMessage(pushed > 0 ? `Konfiguration gespeichert und an ${pushed} Daemon gesendet` : "Konfiguration gespeichert");
      refresh();
    },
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
          {/* B8: the file input is visually hidden; a real button opens the dialog via
              fileRef, the chosen file name is shown next to it; data-testid stays on the input */}
          <input
            ref={fileRef}
            type="file"
            accept=".zip"
            className="hidden"
            data-testid="plugin-upload-input"
            onChange={(e) => {
              const f = e.target.files?.[0];
              setFileName(f ? f.name : null);
              if (f) {
                setUploading(true);
                upload.mutate(f);
              }
            }}
          />
          <Button type="button" variant="primary" testId="plugin-upload-button" onClick={() => fileRef.current?.click()}>
            Plugin-ZIP auswählen…
          </Button>
          <span className="text-sm text-neutral-400" data-testid="plugin-upload-filename">
            {fileName ?? (uploading ? "lädt…" : "keine Datei ausgewählt")}
          </span>
        </div>
        {message && <div className="mt-2 text-sm text-emerald-400" data-testid="plugins-message">{message}</div>}
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Installierte Plugins</h2>
        {list.length === 0 && <div className="text-sm text-neutral-400" data-testid="plugins-empty">Keine Plugins installiert.</div>}
        <div className="space-y-3">
          {list.map((p) => {
            const hasConfig = Object.keys(p.config_defaults ?? {}).length > 0 || Object.keys(p.config ?? {}).length > 0;
            return (
            <div key={p.id} className="rounded border border-neutral-800 p-3" data-testid={`plugin-row-${p.id}`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold" data-testid={`plugin-name-${p.id}`}>{p.name}</span>
                <span className="text-sm text-neutral-400">{p.version ?? "—"} · {p.kind ?? "—"}</span>
                {p.builtin && (
                  <span className="rounded bg-teal-900/60 px-1.5 py-0.5 text-xs text-teal-300" data-testid={`plugin-builtin-${p.id}`}>
                    eingebaut
                  </span>
                )}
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
                {!p.builtin && (
                  <>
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
                  </>
                )}
                {hasConfig && (
                  <Button
                    variant="ghost"
                    testId={`plugin-config-toggle-${p.id}`}
                    onClick={() => {
                      const next = configFor === p.id ? null : p.id;
                      setConfigFor(next);
                      if (next) {
                        const current = p.config && Object.keys(p.config).length > 0 ? p.config : p.config_defaults ?? {};
                        setConfigDraft(JSON.stringify(current, null, 2));
                      }
                    }}
                  >
                    {configFor === p.id ? "Konfiguration schließen" : "Konfiguration bearbeiten"}
                  </Button>
                )}
                <Button variant="ghost" testId={`plugin-logs-${p.id}`} onClick={() => setLogFor(logFor === p.id ? null : p.id)}>
                  Log
                </Button>
                {!p.builtin && (
                  <Button variant="dangerSoft" testId={`plugin-delete-${p.id}`} onClick={() => remove.mutate(p.id)}>
                    Löschen
                  </Button>
                )}
              </div>
              {hasConfig && configFor === p.id && (
                <div className="mt-2 space-y-2" data-testid={`plugin-config-editor-${p.id}`}>
                  <textarea
                    className="h-40 w-full rounded border border-neutral-700 bg-neutral-900 p-2 font-mono text-xs text-neutral-200"
                    data-testid={`plugin-config-text-${p.id}`}
                    value={configDraft}
                    onChange={(e) => setConfigDraft(e.target.value)}
                  />
                  <Button
                    variant="primary"
                    testId={`plugin-config-save-${p.id}`}
                    onClick={() => {
                      try {
                        const parsed = JSON.parse(configDraft || "{}");
                        update.mutate({ id: p.id, body: { config: parsed } });
                      } catch {
                        setMessage("Ungültiges JSON");
                      }
                    }}
                  >
                    Konfiguration speichern
                  </Button>
                </div>
              )}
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
            );
          })}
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
