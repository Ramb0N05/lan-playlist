// ANF-075: playlist direct edit - list, remove, reorder, privileged add, assign/unassign.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AdminUser, PlaylistView } from "../../api/types";
import { Button, Card, IconBtn, Input, Select, formatDuration } from "../../components/ui";

export function PlaylistAdmin() {
  const queryClient = useQueryClient();
  const view = usePollingQuery<PlaylistView>(["admin-playlist"], "/api/admin/playlist");
  const users = usePollingQuery<{ users: AdminUser[] }>(["admin-users"], "/api/admin/users");
  const [link, setLink] = useState("");
  // MOD-367: single select, always visible; "privileged" is one option among the users
  const [assignedUser, setAssignedUser] = useState("");
  const privileged = assignedUser === "privileged";
  const [assignUser, setAssignUser] = useState<Record<number, string>>({});
  const [comment, setComment] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [lastError, setLastError] = useState<{ code: string; message: string } | null>(null);
  const [overrideComment, setOverrideComment] = useState("");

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
  // MOD-399 (D-089): manual shuffle + auto-shuffle toggle
  const shuffle = useMutation({
    mutationFn: () => api.post("/api/admin/playlist/shuffle", {}),
    onSuccess: (data: any) => {
      refresh();
      if (data && data.transfer_completed === false) {
        setMessage("Übertragung läuft beim nächsten Monitoring-Tick");
      }
    },
    onError: (e: any) => setMessage(e.message),
  });
  const toggleAutoShuffle = useMutation({
    mutationFn: (enabled: boolean) => api.put("/api/admin/playlist/auto-shuffle", { enabled }),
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
          {/* MOD-367: exactly one select, always visible; the privileged option replaces the old checkbox */}
          <Select value={assignedUser} onChange={(e) => setAssignedUser(e.target.value)} data-testid="add-user-select">
            <option value="">Nutzer wählen…</option>
            {users.data?.users?.map((u) => (
              <option key={u.id} value={u.id}>
                {u.display_name || u.username}
              </option>
            ))}
            <option value="privileged">privileged (kein Nutzerbudget, keine Gaming-Session nötig)</option>
          </Select>
          <Button
            onClick={() => addSong.mutate({ link, privileged, added_by_user_id: privileged ? null : Number(assignedUser) })}
            disabled={!link || !assignedUser}
            testId="admin-add"
          >
            Hinzufügen
          </Button>
          {/* MOD-399 (D-089): shuffle + auto-shuffle controls in the direct-edit card */}
          <Button variant="ghost" onClick={() => shuffle.mutate()} disabled={shuffle.isPending} testId="shuffle-playlist">
            Shuffle
          </Button>
          <Button
            variant="ghost"
            onClick={() => toggleAutoShuffle.mutate(!p?.auto_shuffle)}
            disabled={toggleAutoShuffle.isPending}
            testId="auto-shuffle-toggle"
          >
            {p?.auto_shuffle ? "Auto-Shuffle: An" : "Auto-Shuffle: Aus"}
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
              <th>Cover</th>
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
                <td>
                  {s.cover_url && (
                    // MOD-398 (D-088): admin playlist row covers are 48x48 (h-12 w-12)
                    <img src={s.cover_url} alt="" className="h-12 w-12 rounded object-cover" data-testid={`cover-${s.id}`} />
                  )}
                </td>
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
                {/* MOD-395 (D-085): no flex-wrap - actions and the user dropdown stay on one line;
                    all action buttons are exactly 32x32 px (IconBtn fixed h-8 w-8) */}
                <td className="whitespace-nowrap py-2">
                  <div className="flex items-center gap-2">
                  <IconBtn testId={`up-${s.id}`} title="Nach oben" onClick={() => reorder.mutate({ song_id: s.id, new_position: Math.max(1, s.position - 1) })}>
                    ↑
                  </IconBtn>
                  <IconBtn testId={`down-${s.id}`} title="Nach unten" onClick={() => reorder.mutate({ song_id: s.id, new_position: s.position + 1 })}>
                    ↓
                  </IconBtn>
                  {/* MOD-387: action buttons as icons with tooltip (old text as title) */}
                  <IconBtn testId={`del-${s.id}`} title="Entfernen" danger onClick={() => removeSong.mutate(s.id)}>
                    🗑
                  </IconBtn>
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
                      <IconBtn
                        testId={`assign-${s.id}`}
                        title="Zuordnen"
                        disabled={!assignUser[s.id]}
                        onClick={() => assign.mutate({ id: s.id, userId: Number(assignUser[s.id]) })}
                      >
                        👤
                      </IconBtn>
                    </>
                  ) : (
                    <IconBtn testId={`unassign-${s.id}`} title="Zuordnung aufheben" onClick={() => unassign.mutate(s.id)}>
                      ❌
                    </IconBtn>
                  )}
                  </div>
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
