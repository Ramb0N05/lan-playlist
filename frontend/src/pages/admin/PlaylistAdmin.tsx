// ANF-075: playlist direct edit - list, remove, reorder, privileged add, assign/unassign.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AdminUser, PlaylistView } from "../../api/types";
import { Button, Card, Input, Select, formatDuration } from "../../components/ui";

export function PlaylistAdmin() {
  const queryClient = useQueryClient();
  const view = usePollingQuery<PlaylistView>(["admin-playlist"], "/api/admin/playlist");
  const users = usePollingQuery<{ users: AdminUser[] }>(["admin-users"], "/api/admin/users");
  const [link, setLink] = useState("");
  const [privileged, setPrivileged] = useState(false);
  const [assignUser, setAssignUser] = useState<Record<number, string>>({});
  const [comment, setComment] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [lastError, setLastError] = useState<{ code: string; message: string } | null>(null);
  const [overrideComment, setOverrideComment] = useState("");
  const [assignedUser, setAssignedUser] = useState("");

  // steps the admin/playlist_manager may override individually (ANF-034/036)
  const OVERRIDABLE = new Set(["add_after_sunrise", "latest_add_time", "gaming_required", "duplicate", "max_song_min", "budget"]);

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["admin-playlist"] });

  const addSong = useMutation({
    mutationFn: (body: unknown) => api.post("/api/admin/playlist/songs", body),
    onSuccess: () => {
      refresh();
      setLink("");
      setMessage(null);
      setLastError(null);
      setOverrideComment("");
    },
    onError: (e: any) => {
      setMessage(e.message);
      if (OVERRIDABLE.has(e.code)) {
        setLastError({ code: e.code, message: e.message });
      } else {
        setLastError(null);
      }
    },
  });
  const removeSong = useMutation({
    mutationFn: (id: number) => api.del(`/api/admin/playlist/songs/${id}`),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const reorder = useMutation({
    mutationFn: (body: { song_id: number; new_position: number }) => api.put("/api/admin/playlist/reorder", body),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const assign = useMutation({
    mutationFn: ({ id, userId }: { id: number; userId: number }) =>
      api.put(`/api/admin/playlist/songs/${id}/assign`, { user_id: userId, override_comment: comment || undefined }),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });
  const unassign = useMutation({
    mutationFn: (id: number) => api.put(`/api/admin/playlist/songs/${id}/unassign`),
    onSuccess: refresh,
    onError: (e: any) => setMessage(e.message),
  });

  const p = view.data;
  return (
    <div className="space-y-4" data-testid="playlist-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Playlist direkt bearbeiten</h2>
        {p?.playlist?.name && (
          <div className="mb-2 text-sm" data-testid="playlist-info">
            Aktive Playlist: {p.playlist.name} · {p.playlist.public ? "öffentlich" : "PRIVAT – Warnung: Playlist muss öffentlich sein (ANF-007)"} ·{" "}
            {p.playlist.total_tracks ?? 0} Songs
          </div>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <Input placeholder="Track-Link oder ID" value={link} onChange={(e) => setLink(e.target.value)} data-testid="admin-link" />
          <label className="flex items-center gap-1 text-sm">
            <input type="checkbox" checked={privileged} onChange={(e) => setPrivileged(e.target.checked)} data-testid="privileged-toggle" />
            privileged (kein Nutzerbudget, keine Gaming-Session nötig)
          </label>
          {!privileged && (
            <Select value={assignedUser} onChange={(e) => setAssignedUser(e.target.value)} data-testid="add-user-select">
              <option value="">Nutzer wählen…</option>
              {users.data?.users?.map((u) => (
                <option key={u.id} value={u.id}>
                  {u.display_name || u.username}
                </option>
              ))}
            </Select>
          )}
          <Button
            onClick={() => addSong.mutate({ link, privileged, added_by_user_id: privileged ? null : Number(assignedUser) })}
            disabled={!link || (!privileged && !assignedUser)}
            testId="admin-add"
          >
            Hinzufügen
          </Button>
        </div>
        {message && <div className="mt-2 text-sm text-amber-400" data-testid="playlist-message">{message}</div>}
        {lastError && (
          <div className="mt-2 space-y-2 rounded border border-amber-600 p-2" data-testid="override-box">
            <div className="text-sm text-amber-400">Grenzwert-Warnung: {lastError.message}</div>
            <div className="flex flex-wrap items-center gap-2">
              <Input
                placeholder="Kommentar (Pflicht für die Übersteuerung)"
                value={overrideComment}
                onChange={(e) => setOverrideComment(e.target.value)}
                data-testid="add-override-comment"
              />
              <Button
                variant="danger"
                disabled={!overrideComment}
                onClick={() => addSong.mutate({ link, privileged, added_by_user_id: privileged ? null : Number(assignedUser), overrides: [lastError.code], override_comment: overrideComment })}
                testId="add-override"
              >
                Trotzdem hinzufügen (Admin-Übersteuerung)
              </Button>
            </div>
          </div>
        )}
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Songs</h2>
        <table className="w-full text-left text-sm" data-testid="playlist-table">
          <thead>
            <tr className="text-neutral-400">
              <th>Pos</th>
              <th>Titel</th>
              <th>Interpret</th>
              <th>Länge</th>
              <th>Hinzugefügt von</th>
              <th>Aktionen</th>
            </tr>
          </thead>
          <tbody>
            {p?.songs?.map((s, idx) => (
              <tr key={s.id} data-testid={`song-row-${s.id}`} className="border-b border-neutral-800 last:border-0">
                <td>{s.position}</td>
                <td>{s.title}</td>
                <td>{s.artist}</td>
                <td>{formatDuration(s.duration_ms)}</td>
                <td>
                  {s.privileged ? (
                    "privileged"
                  ) : (
                    <>
                      {s.added_by}
                      {s.added_by_role && s.added_by_role !== (p?.songs?.[0]?.default_role ?? "user") && (
                        <span className="ml-1 rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-song-${s.id}`}>
                          {s.added_by_role}
                        </span>
                      )}
                    </>
                  )}
                </td>
                <td className="flex flex-wrap gap-1 py-2">
                  <Button variant="ghost" onClick={() => reorder.mutate({ song_id: s.id, new_position: Math.max(1, s.position - 1) })} testId={`up-${s.id}`}>
                    ↑
                  </Button>
                  <Button variant="ghost" onClick={() => reorder.mutate({ song_id: s.id, new_position: s.position + 1 })} testId={`down-${s.id}`}>
                    ↓
                  </Button>
                  <Button variant="danger" onClick={() => removeSong.mutate(s.id)} testId={`del-${s.id}`}>
                    Entfernen
                  </Button>
                  {s.privileged ? (
                    <>
                      <Select
                        value={assignUser[s.id] ?? ""}
                        onChange={(e) => setAssignUser({ ...assignUser, [s.id]: e.target.value })}
                        data-testid={`assign-select-${s.id}`}
                      >
                        <option value="">Nutzer zuordnen…</option>
                        {users.data?.users?.map((u) => (
                          <option key={u.id} value={u.id}>
                            {u.username}
                          </option>
                        ))}
                      </Select>
                      <Button onClick={() => assign.mutate({ id: s.id, userId: Number(assignUser[s.id]) })} testId={`assign-${s.id}`}>
                        Zuordnen
                      </Button>
                    </>
                  ) : (
                    <Button variant="ghost" onClick={() => unassign.mutate(s.id)} testId={`unassign-${s.id}`}>
                      Zuordnung aufheben
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <Input className="mt-2" placeholder="Override-Kommentar (Pflicht bei Grenzwert-Übergehung)" value={comment} onChange={(e) => setComment(e.target.value)} data-testid="override-comment" />
      </Card>
    </div>
  );
}
