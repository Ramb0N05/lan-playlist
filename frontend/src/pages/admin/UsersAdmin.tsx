// ANF-072..074: user management, lockdown switch, budget correction, gaming sessions.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AdminUser } from "../../api/types";
import { Button, Card, Input, Select, Toggle, formatSec } from "../../components/ui";

export function UsersAdmin({ staffOnly = false }: { staffOnly?: boolean }) {
  const queryClient = useQueryClient();
  const users = usePollingQuery<{ users: AdminUser[] }>(["admin-users"], "/api/admin/users");
  const roles = usePollingQuery<{ roles: { name: string; display_name: string; is_default: boolean }[] }>(["admin-roles"], "/api/admin/roles");
  const defaultRole = roles.data?.roles?.find((r) => r.is_default)?.name ?? "user";
  const roleDisplay = (name: string) => roles.data?.roles?.find((r) => r.name === name)?.display_name ?? name;
  const [newName, setNewName] = useState("");
  const [newPw, setNewPw] = useState("");
  const [newPwRepeat, setNewPwRepeat] = useState("");
  const [newRole, setNewRole] = useState("user");
  const [lockdown, setLockdown] = useState(false);
  const [correction, setCorrection] = useState<Record<number, string>>({});
  const [correctionComment, setCorrectionComment] = useState("");
  const [selectedUsers, setSelectedUsers] = useState<number[]>([]);
  const [bonusMin, setBonusMin] = useState<string>("none");
  const [message, setMessage] = useState<string | null>(null);
  const [resetPw, setResetPw] = useState<Record<string, string>>({});
  const [displayNames, setDisplayNames] = useState<Record<number, string>>({});

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["admin-users"] });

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
  const correct = useMutation({
    mutationFn: ({ id, delta }: { id: number; delta: number }) =>
      api.put(`/api/admin/users/${id}/budget-correction`, { delta_sec: delta, comment: correctionComment }),
    onSuccess: () => {
      refresh();
      setMessage("Budget korrigiert.");
    },
    onError: (e: any) => setMessage(e.message),
  });
  const deleteUser = useMutation({
    mutationFn: (id: number) => api.del(`/api/admin/users/${id}`),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const updateUser = useMutation({
    mutationFn: ({ id, ...body }: { id: number } & Record<string, unknown>) => api.put(`/api/admin/users/${id}`, body),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const gaming = useMutation({
    mutationFn: (body: { user_ids: number[]; bonus_min: number | null }) => api.post("/api/admin/gaming-sessions", body),
    onSuccess: () => setMessage("Gaming-Session bestätigt."),
    onError: (e: any) => setMessage(e.message),
  });

  return (
    <div className="space-y-4" data-testid="users-admin">
      {!staffOnly && (
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Nutzer anlegen</h2>
        <div className="flex flex-wrap gap-2" data-testid="user-create">
          <Input placeholder="Benutzername" value={newName} onChange={(e) => setNewName(e.target.value)} />
          <Input type="password" placeholder="Passwort" value={newPw} onChange={(e) => setNewPw(e.target.value)} data-testid="new-password" />
          <Input type="password" placeholder="Passwort wiederholen" value={newPwRepeat} onChange={(e) => setNewPwRepeat(e.target.value)} data-testid="new-password-repeat" />
          <span className="text-xs text-neutral-500" data-testid="password-rules">Mindestens 8 Zeichen; Wiederholung muss übereinstimmen</span>
          <Select value={newRole} onChange={(e) => setNewRole(e.target.value)} data-testid="user-role">
            <option value="user">user</option>
            <option value="playlist_manager">playlist_manager</option>
            <option value="admin">admin</option>
          </Select>
          <Button
            onClick={() => createUser.mutate({ username: newName, password: newPw, password_repeat: newPwRepeat, role: newRole })}
            disabled={!newName || !newPw || newPw !== newPwRepeat}
            testId="user-create-btn"
          >
            Anlegen
          </Button>
        </div>
      </Card>
      )}

      {!staffOnly && (
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Globaler Lockdown</h2>
        <div data-testid="lockdown-box">
          <Toggle
            checked={lockdown}
            onChange={(v) => setLock.mutate(v)}
            label="Lockdown aktiv (sperrt alle außer Admin)"
            testId="lockdown-toggle"
          />
        </div>
      </Card>
      )}

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Nutzer verwalten</h2>
        <ul className="space-y-2 text-sm" data-testid="user-list">
          {users.data?.users?.map((u) => (
            <li key={u.id} className="space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span data-testid={`user-row-${u.id}`}>
                  {u.display_name || u.username} ({u.username}){" "}
                  {u.role !== defaultRole && (
                    <span className="rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-${u.id}`}>
                      {roleDisplay(u.role)}
                    </span>
                  )}{" "}
                  {u.login_disabled ? "– Login deaktiviert" : ""} · Gaming-Sessions bestätigt (heute): {u.gaming_sessions ?? 0}
                </span>
                {!staffOnly && (
                  <>
                    <Button
                      variant={u.login_disabled ? "primary" : "danger"}
                      onClick={() => setDisabled.mutate({ id: u.id, disabled: !u.login_disabled })}
                      testId={`disable-${u.id}`}
                    >
                      {u.login_disabled ? "Login aktivieren" : "Login deaktivieren"}
                    </Button>
                    <Button variant="ghost" onClick={() => setResetPw({ ...resetPw, [u.id]: "", [u.id + "r"]: "" })} testId={`resetpw-toggle-${u.id}`}>
                      Passwort zurücksetzen
                    </Button>
                    <Button variant="danger" onClick={() => deleteUser.mutate(u.id)} testId={`delete-${u.id}`}>
                      Löschen
                    </Button>
                    <Input
                      placeholder="Anzeigename (optional)"
                      value={displayNames[u.id] ?? u.display_name ?? ""}
                      onChange={(e) => setDisplayNames({ ...displayNames, [u.id]: e.target.value })}
                      data-testid={`display-name-${u.id}`}
                    />
                    <Button
                      variant="ghost"
                      onClick={() => updateUser.mutate({ id: u.id, display_name: displayNames[u.id] ?? u.display_name ?? "" })}
                      testId={`display-name-save-${u.id}`}
                    >
                      Anzeigename speichern
                    </Button>
                  </>
                )}
                {resetPw[u.id] !== undefined && (
                  <div className="flex flex-wrap items-center gap-2">
                    <Input
                      type="password"
                      placeholder="Neues Passwort"
                      value={resetPw[u.id] ?? ""}
                      onChange={(e) => setResetPw({ ...resetPw, [u.id]: e.target.value })}
                      data-testid={`resetpw-${u.id}`}
                    />
                    <Input
                      type="password"
                      placeholder="Neues Passwort wiederholen"
                      value={resetPw[u.id + "r"] ?? ""}
                      onChange={(e) => setResetPw({ ...resetPw, [u.id + "r"]: e.target.value })}
                      data-testid={`resetpw-repeat-${u.id}`}
                    />
                    <span className="text-xs text-neutral-500">Mindestens 8 Zeichen</span>
                    <Button
                      disabled={!resetPw[u.id] || resetPw[u.id] !== resetPw[u.id + "r"]}
                      onClick={() => updateUser.mutate({ id: u.id, password: resetPw[u.id], password_repeat: resetPw[u.id + "r"] })}
                      testId={`resetpw-save-${u.id}`}
                    >
                      Passwort setzen
                    </Button>
                  </div>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  type="number"
                  placeholder="Korrektur in Sekunden (z. B. 60 oder -60)"
                  value={correction[u.id] ?? ""}
                  onChange={(e) => setCorrection({ ...correction, [u.id]: e.target.value })}
                  data-testid={`correction-${u.id}`}
                />
                <Input
                  placeholder="Kommentar (Pflicht)"
                  value={correctionComment}
                  onChange={(e) => setCorrectionComment(e.target.value)}
                  data-testid="correction-comment"
                />
                <Button
                  onClick={() => correct.mutate({ id: u.id, delta: Number(correction[u.id] || 0) })}
                  disabled={!correction[u.id] || !correctionComment}
                  testId={`correct-${u.id}`}
                >
                  Budget korrigieren
                </Button>
                <label className="flex items-center gap-1">
                  <input
                    type="checkbox"
                    checked={selectedUsers.includes(u.id)}
                    onChange={(e) =>
                      setSelectedUsers(e.target.checked ? [...selectedUsers, u.id] : selectedUsers.filter((x) => x !== u.id))
                    }
                  />
                  Gaming-Session
                </label>
              </div>
            </li>
          ))}
        </ul>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Gaming-Session bestätigen</h2>
        <div className="flex flex-wrap items-center gap-2" data-testid="gaming-box">
          <Select value={bonusMin} onChange={(e) => setBonusMin(e.target.value)} data-testid="bonus-select">
            <option value="none">kein Bonus</option>
            <option value="2">2 Minuten</option>
            <option value="3">3 Minuten</option>
            <option value="4">4 Minuten</option>
            <option value="5">5 Minuten</option>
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
      <div className="text-xs text-neutral-500">Budgetwerte: siehe Statistik-Seite ({formatSec(0)}-Format mm:ss)</div>
    </div>
  );
}
