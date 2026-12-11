// ANF-072..074: user management - compact one-line rows with icon buttons + tooltips,
// edit dialog for password reset / budget correction / display name, lockdown switch button.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AdminUser } from "../../api/types";
import { Button, Card, Input, Select } from "../../components/ui";

function IconBtn({ testId, title, onClick, danger, children, disabled }: {
  testId: string; title: string; onClick: () => void; danger?: boolean; children: string; disabled?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      title={title}
      data-testid={testId}
      className={`rounded px-1.5 py-0.5 text-xs ${danger ? "bg-red-900/60 hover:bg-red-800" : "bg-neutral-800 hover:bg-neutral-700"} disabled:opacity-40`}
    >
      {children}
    </button>
  );
}

export function UsersAdmin({ staffOnly = false }: { staffOnly?: boolean }) {
  const queryClient = useQueryClient();
  const users = usePollingQuery<{ users: AdminUser[] }>(["admin-users"], "/api/admin/users");
  const roles = usePollingQuery<{ roles: { name: string; display_name: string; is_default: boolean }[] }>(["admin-roles"], "/api/admin/roles");
  const events = usePollingQuery<{ events: { id: number; status: string; config: { bonus_min_min: number; bonus_max_min: number } | null }[] }>(["admin-events"], "/api/admin/events");
  const [newName, setNewName] = useState("");
  const [newDisplay, setNewDisplay] = useState("");
  const [newPw, setNewPw] = useState("");
  const [newPwRepeat, setNewPwRepeat] = useState("");
  const [newRole, setNewRole] = useState("");
  const [lockdown, setLockdown] = useState(false);
  const [selectedUsers, setSelectedUsers] = useState<number[]>([]);
  const [bonusMin, setBonusMin] = useState<string>("none");
  const [message, setMessage] = useState<string | null>(null);
  const [editUser, setEditUser] = useState<AdminUser | null>(null);
  const [editPw, setEditPw] = useState("");
  const [editPwRepeat, setEditPwRepeat] = useState("");
  const [editDelta, setEditDelta] = useState("");
  const [editComment, setEditComment] = useState("");
  const [editDisplay, setEditDisplay] = useState("");

  const activeConfig = events.data?.events?.find((e) => e.status === "active")?.config ?? null;
  const bonusOptions: number[] = activeConfig
    ? Array.from({ length: activeConfig.bonus_max_min - activeConfig.bonus_min_min + 1 }, (_, i) => activeConfig.bonus_min_min + i)
    : [2, 3, 4, 5];

  const defaultRole = roles.data?.roles?.find((r) => r.is_default)?.name ?? "user";
  const roleDisplay = (name: string) => roles.data?.roles?.find((r) => r.name === name)?.display_name ?? name;

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["admin-users"] });
    queryClient.invalidateQueries({ queryKey: ["admin-roles"] });
  };

  const createUser = useMutation({
    mutationFn: (body: unknown) => api.post("/api/admin/users", body),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const setDisabled = useMutation({
    mutationFn: ({ id, disabled }: { id: number; disabled: boolean }) => api.put(`/api/admin/users/${id}/login-disabled`, { disabled }),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const setLock = useMutation({
    mutationFn: (enabled: boolean) => api.put("/api/admin/lockdown", { enabled }),
    onSuccess: () => setLockdown(!lockdown),
    onError: (e: any) => setMessage(e.message),
  });
  const deleteUser = useMutation({
    mutationFn: (id: number) => api.del(`/api/admin/users/${id}`),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const updateUser = useMutation({
    mutationFn: ({ id, ...body }: { id: number } & Record<string, unknown>) => api.put(`/api/admin/users/${id}`, body),
    onSuccess: () => {
      refresh();
      setEditUser(null);
    },
    onError: (e: any) => setMessage(e.message),
  });
  const correct = useMutation({
    mutationFn: ({ id, delta }: { id: number; delta: number }) =>
      api.put(`/api/admin/users/${id}/budget-correction`, { delta_sec: delta, comment: editComment }),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const gaming = useMutation({
    mutationFn: (body: { user_ids: number[]; bonus_min: number | null }) => api.post("/api/admin/gaming-sessions", body),
    onSuccess: () => {
      setMessage("Gaming-Session bestätigt.");
      refresh(); // update gaming counters immediately, no reload needed
    },
    onError: (e: any) => setMessage(e.message),
  });

  return (
    <div className="space-y-4" data-testid="users-admin">
      {!staffOnly && (
        <Card>
          <h2 className="mb-2 text-lg font-semibold">Nutzer anlegen</h2>
          <div className="space-y-2" data-testid="user-create">
            <div className="flex flex-wrap gap-2">
              <Input placeholder="Benutzername" value={newName} onChange={(e) => setNewName(e.target.value)} data-testid="new-username" />
              <Input placeholder="Anzeigename (optional)" value={newDisplay} onChange={(e) => setNewDisplay(e.target.value)} data-testid="new-display-name" />
              <Select value={newRole} onChange={(e) => setNewRole(e.target.value)} data-testid="user-role">
                <option value="">(Standardrolle)</option>
                {roles.data?.roles?.map((r) => (
                  <option key={r.name} value={r.name}>
                    {r.display_name}
                  </option>
                ))}
              </Select>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Input type="password" placeholder="Passwort" value={newPw} onChange={(e) => setNewPw(e.target.value)} data-testid="new-password" />
              <Input type="password" placeholder="Passwort wiederholen" value={newPwRepeat} onChange={(e) => setNewPwRepeat(e.target.value)} data-testid="new-password-repeat" />
              <span className="text-xs text-neutral-500" data-testid="password-rules">Mindestens 8 Zeichen; Wiederholung muss übereinstimmen</span>
              <Button
                onClick={() => createUser.mutate({ username: newName, display_name: newDisplay || null, password: newPw, password_repeat: newPwRepeat, role: newRole || null })}
                disabled={!newName || !newPw || newPw !== newPwRepeat}
                testId="user-create-btn"
              >
                Anlegen
              </Button>
            </div>
          </div>
        </Card>
      )}

      {!staffOnly && (
        <Card>
          <h2 className="mb-2 text-lg font-semibold">Globaler Lockdown</h2>
          <div data-testid="lockdown-box">
            <Button
              variant={lockdown ? "primary" : "danger"}
              onClick={() => setLock.mutate(!lockdown)}
              testId="lockdown-toggle"
            >
              {lockdown ? "Logins freigeben" : "Logins deaktivieren"}
            </Button>
            <span className="ml-2 text-sm text-neutral-400">
              {lockdown ? "Alle Rollen außer Admin sind gesperrt." : "Nur Admins können sich anmelden, wenn aktiviert."}
            </span>
          </div>
        </Card>
      )}

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Nutzer verwalten</h2>
        <ul className="divide-y divide-neutral-800 text-sm" data-testid="user-list">
          {users.data?.users?.map((u) => (
            <li key={u.id} className="flex flex-wrap items-center justify-between gap-2 py-1.5" data-testid={`user-row-${u.id}`}>
              <span className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={selectedUsers.includes(u.id)}
                  onChange={(e) =>
                    setSelectedUsers(e.target.checked ? [...selectedUsers, u.id] : selectedUsers.filter((x) => x !== u.id))
                  }
                  title="Für Gaming-Session auswählen"
                  data-testid={`select-${u.id}`}
                />
                <span>
                  {u.display_name || u.username} ({u.username})
                  {u.role !== defaultRole && (
                    <span className="ml-1 rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-${u.id}`}>
                      {roleDisplay(u.role)}
                    </span>
                  )}
                  {u.login_disabled && <span className="ml-1 text-red-400">(Login deaktiviert)</span>}
                  <span className="ml-1 text-neutral-500" data-testid={`gaming-count-${u.id}`}>
                    Gaming heute: {u.gaming_sessions ?? 0}
                  </span>
                </span>
              </span>
              <span className="flex items-center gap-2">
                <IconBtn testId={`edit-${u.id}`} title="Bearbeiten (Passwort zurücksetzen, Budget korrigieren, Anzeigename)" onClick={() => { setEditUser(u); setEditDisplay(u.display_name ?? ""); setEditPw(""); setEditPwRepeat(""); setEditDelta(""); setEditComment(""); }}>
                  ✎
                </IconBtn>
                {!staffOnly && (
                  <>
                    <IconBtn
                      testId={`disable-${u.id}`}
                      title={u.is_admin_role ? "Admin-Login kann nicht deaktiviert werden" : u.login_disabled ? "Login aktivieren" : "Login deaktivieren"}
                      disabled={u.is_admin_role}
                      onClick={() => setDisabled.mutate({ id: u.id, disabled: !u.login_disabled })}
                    >
                      {u.login_disabled ? "🔓" : "🔒"}
                    </IconBtn>
                    <IconBtn testId={`delete-${u.id}`} title="Nutzer löschen" danger onClick={() => deleteUser.mutate(u.id)}>
                      🗑
                    </IconBtn>
                  </>
                )}
              </span>
            </li>
          ))}
        </ul>
      </Card>

      {editUser && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60" data-testid="user-edit-dialog">
          <Card className="w-96 space-y-2">
            <h2 className="text-lg font-semibold">Nutzer bearbeiten: {editUser.username}</h2>
            <Input placeholder="Anzeigename (optional)" value={editDisplay} onChange={(e) => setEditDisplay(e.target.value)} data-testid="edit-display-name" />
            <Button variant="ghost" onClick={() => updateUser.mutate({ id: editUser.id, display_name: editDisplay })} testId="edit-save-display">
              Anzeigename speichern
            </Button>
            <div className="space-y-1 border-t border-neutral-800 pt-2">
              <div className="text-sm font-semibold">Passwort zurücksetzen</div>
              <Input type="password" placeholder="Neues Passwort" value={editPw} onChange={(e) => setEditPw(e.target.value)} data-testid="edit-password" />
              <Input type="password" placeholder="Neues Passwort wiederholen" value={editPwRepeat} onChange={(e) => setEditPwRepeat(e.target.value)} data-testid="edit-password-repeat" />
              <span className="text-xs text-neutral-500">Mindestens 8 Zeichen</span>
              <Button
                variant="ghost"
                disabled={!editPw || editPw !== editPwRepeat}
                onClick={() => updateUser.mutate({ id: editUser.id, password: editPw, password_repeat: editPwRepeat })}
                testId="edit-save-password"
              >
                Passwort setzen
              </Button>
            </div>
            <div className="space-y-1 border-t border-neutral-800 pt-2">
              <div className="text-sm font-semibold">Budget korrigieren</div>
              <Input type="number" placeholder="Korrektur in Sekunden (z. B. 60 oder -60)" value={editDelta} onChange={(e) => setEditDelta(e.target.value)} data-testid="edit-correction" />
              <Input placeholder="Kommentar (Pflicht)" value={editComment} onChange={(e) => setEditComment(e.target.value)} data-testid="edit-correction-comment" />
              <Button
                variant="ghost"
                disabled={!editDelta || !editComment}
                onClick={() => correct.mutate({ id: editUser.id, delta: Number(editDelta) })}
                testId="edit-save-correction"
              >
                Budget korrigieren
              </Button>
            </div>
            <Button variant="ghost" onClick={() => setEditUser(null)} testId="edit-close">Schließen</Button>
          </Card>
        </div>
      )}

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Gaming-Session bestätigen</h2>
        <div className="flex flex-wrap items-center gap-2" data-testid="gaming-box">
          <Select value={bonusMin} onChange={(e) => setBonusMin(e.target.value)} data-testid="bonus-select">
            <option value="none">kein Bonus</option>
            {bonusOptions.map((b) => (
              <option key={b} value={b}>{b} Minuten</option>
            ))}
          </Select>
          <Button
            onClick={() => gaming.mutate({ user_ids: selectedUsers, bonus_min: bonusMin === "none" ? null : Number(bonusMin) })}
            disabled={selectedUsers.length === 0}
            testId="gaming-confirm"
          >
            Session bestätigen
          </Button>
        </div>
      </Card>

      {message && <div className="text-sm text-amber-400" data-testid="users-message">{message}</div>}
    </div>
  );
}
