// Rollenverwaltung: anlegen/bearbeiten/löschen, Anzeigename je Rolle, granulare
// Rechtematrix, genau eine Standardrolle, Admin-Rolle geschützt.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import { Button, Card, Input, Toggle } from "../../components/ui";

interface RoleItem {
  name: string;
  display_name: string;
  permissions: Record<string, boolean>;
  is_default: boolean;
  is_admin_role: boolean;
  user_count: number;
}

// T2: permission checkboxes grouped by prefix with German group headings
// B5: playlist.sync in "Playlist", stats.view in "System", logs.audit.view in "Logs";
// the former "Audit/Statistik" group is gone - every key lives in exactly one group
// E3: lockdown -> users.lockdown, budget.correct -> users.budget.correct,
// gaming.confirm -> users.gaming.confirm; groups "Budget/Gaming" and
// "Geräte/Spotify" removed; device.manage + spotify.auth moved to "System";
// keys sorted alphabetically within each group
const PERMISSION_GROUPS: [string, string[]][] = [
  ["Playlist", ["playlist.edit", "playlist.reorder", "playlist.shuffle", "playlist.sync", "playlist.view"]],
  ["Nutzer", ["users.budget.correct", "users.edit", "users.gaming.confirm", "users.lock", "users.lockdown", "users.manage", "users.view"]],
  ["Veranstaltung", ["events.manage", "events.view"]],
  ["Monitoring", ["controls.volume", "monitoring.control", "monitoring.view"]],
  ["Logs", ["logs.audit.view", "logs.backend.view", "logs.daemon.view"]],  // D-106 + B5
  ["System", ["device.manage", "roles.manage", "spotify.auth", "stats.export", "stats.view"]],
  ["Plugins", ["plugins.manage"]],  // PLG-ANF-009
];

function permissionGroups(allPerms: string[]): [string, string[]][] {
  const known = PERMISSION_GROUPS.map(([, perms]) => perms).flat();
  const groups = PERMISSION_GROUPS.map(([title, perms]) => [title, perms.filter((p) => allPerms.includes(p))] as [string, string[]]);
  const rest = allPerms.filter((p) => !known.includes(p));
  if (rest.length) groups.push(["Sonstige", rest]);
  return groups.filter(([, perms]) => perms.length > 0);
}

export function RolesAdmin() {
  const queryClient = useQueryClient();
  const roles = usePollingQuery<{ roles: RoleItem[]; all_permissions: string[] }>(["admin-roles"], "/api/admin/roles");
  const [newName, setNewName] = useState("");
  const [newDisplay, setNewDisplay] = useState("");
  const [newPerms, setNewPerms] = useState<Record<string, boolean>>({});
  const [message, setMessage] = useState<string | null>(null);

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["admin-roles"] });

  const createRole = useMutation({
    mutationFn: (body: unknown) => api.post("/api/admin/roles", body),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const updateRole = useMutation({
    mutationFn: ({ name, body }: { name: string; body: unknown }) => api.put(`/api/admin/roles/${name}`, body),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const deleteRole = useMutation({
    mutationFn: (name: string) => api.del(`/api/admin/roles/${name}`),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });

  const allPerms = roles.data?.all_permissions ?? [];

  return (
    <div className="space-y-4" data-testid="roles-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Rolle anlegen</h2>
        <div className="flex flex-wrap items-center gap-2" data-testid="role-create">
          <Input placeholder="Rollenname (intern)" value={newName} onChange={(e) => setNewName(e.target.value)} data-testid="role-name" />
          <Input placeholder="Anzeigename" value={newDisplay} onChange={(e) => setNewDisplay(e.target.value)} data-testid="role-display-name" />
          <Button
            onClick={() => createRole.mutate({ name: newName, display_name: newDisplay || newName, permissions: newPerms })}
            disabled={!newName}
            testId="role-create-btn"
          >
            Anlegen
          </Button>
        </div>
        <div className="mt-2 space-y-3" data-testid="role-create-perms">
          {permissionGroups(allPerms).map(([title, groupPerms]) => (
            <div key={title}>
              <div className="mb-1 text-xs font-semibold text-neutral-400">{title}</div>
              <div className="grid gap-2 md:grid-cols-2">
                {groupPerms.map((p) => (
                  <label key={p} className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      checked={!!newPerms[p]}
                      onChange={(e) => setNewPerms({ ...newPerms, [p]: e.target.checked })}
                    />
                    {p}
                  </label>
                ))}
              </div>
            </div>
          ))}
        </div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Rollen</h2>
        <ul className="space-y-3" data-testid="role-list">
          {roles.data?.roles?.map((r) => (
            <li key={r.name} className="space-y-1 border-b border-neutral-800 pb-2" data-testid={`role-${r.name}`}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span>
                  <strong>{r.display_name}</strong> ({r.name}) · {r.user_count} Nutzer{" "}
                  {r.is_default && <span className="rounded bg-emerald-800 px-1 text-xs">Standardrolle</span>}
                  {r.is_admin_role && <span className="whitespace-nowrap rounded bg-indigo-800 px-1 text-xs">Admin-Rolle (alle Rechte, nicht löschbar)</span>}
                </span>
                {!r.is_admin_role && (
                  <Button
                    variant="danger"
                    onClick={() => deleteRole.mutate(r.name)}
                    disabled={r.user_count > 0 || r.is_default}
                    title={r.is_default ? "Standardrolle kann nicht gelöscht werden" : "Rolle löschen"}
                    testId={`role-delete-${r.name}`}
                  >
                    Löschen
                  </Button>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  placeholder="Anzeigename"
                  defaultValue={r.display_name}
                  data-testid={`role-display-${r.name}`}
                  onBlur={(e) => updateRole.mutate({ name: r.name, body: { display_name: e.target.value } })}
                />
                {!r.is_admin_role && (
                  <Toggle
                    checked={r.is_default}
                    onChange={(v) => v && updateRole.mutate({ name: r.name, body: { is_default: true } })}
                    label="Als Standardrolle setzen"
                    testId={`role-default-${r.name}`}
                  />
                )}
              </div>
              {!r.is_admin_role && (
                <div className="space-y-2">
                  {permissionGroups(allPerms).map(([title, groupPerms]) => (
                    <div key={title}>
                      <div className="mb-1 text-xs font-semibold text-neutral-400">{title}</div>
                      <div className="grid gap-2 md:grid-cols-2">
                        {groupPerms.map((p) => (
                          <label key={p} className="flex items-center gap-2 text-xs">
                            <input
                              type="checkbox"
                              defaultChecked={!!r.permissions[p]}
                              onChange={(e) =>
                                updateRole.mutate({ name: r.name, body: { permissions: { ...r.permissions, [p]: e.target.checked } } })
                              }
                            />
                            {p}
                          </label>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </li>
          ))}
        </ul>
        {message && <div className="mt-2 text-sm text-amber-400" data-testid="roles-message">{message}</div>}
      </Card>
    </div>
  );
}
