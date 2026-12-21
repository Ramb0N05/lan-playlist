// ANF-075: playlist direct edit - list, remove, reorder, privileged add, assign/unassign.
// T5: mobile card per song below md, table from md on; C8: every song row uses 2px
// vertical padding (py-0.5) and an exactly 48x48 cover from the 64x64 source;
// the add row stacks vertically on phones; shuffle buttons live in their own row.
import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AdminSong, AdminUser, Me, PlaylistView } from "../../api/types";
import { Button, Card, IconBtn, Input, Select, formatDuration } from "../../components/ui";
import { ConfirmDialog, Dialog } from "../../components/Dialog";
import { SongDetailDialog, type SongDetail } from "../../components/SongDetailDialog";
import { formatDateTime } from "../../lib/datetime";

function useIsMobile() {
  const [isMobile, setIsMobile] = useState(() => window.matchMedia("(max-width: 767px)").matches);
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const onChange = () => setIsMobile(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return isMobile;
}

export function PlaylistAdmin() {
  const queryClient = useQueryClient();
  const isMobile = useIsMobile();
  const view = usePollingQuery<PlaylistView>(["admin-playlist"], "/api/admin/playlist");
  const users = usePollingQuery<{ users: AdminUser[] }>(["admin-users"], "/api/admin/users");
  // block 9: sync button only with the dedicated playlist.sync permission
  const me = usePollingQuery<Me>(["me"], "/api/auth/me", { refetchInterval: false });
  const canSync = !!me.data?.permissions?.["playlist.sync"];
  const [link, setLink] = useState("");
  // MOD-367: single select, always visible; "privileged" is one option among the users
  const [assignedUser, setAssignedUser] = useState("");
  const privileged = assignedUser === "privileged";
  const [assignUser, setAssignUser] = useState<Record<number, string>>({});
  const [comment, setComment] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [lastError, setLastError] = useState<{ code: string; message: string } | null>(null);
  const [overrideComment, setOverrideComment] = useState("");
  // D-458: song detail dialog from the playlist covers (cover-{id}, mobile card + table)
  const [detail, setDetail] = useState<SongDetail | null>(null);
  const openDetail = (s: AdminSong) => {
    setDetail({
      song_id: s.id,
      position: s.position,
      title: s.title,
      artist: s.artist,
      duration_ms: s.duration_ms,
      added_by: s.added_by,
      added_by_role: s.added_by_role,
      added_by_role_display_name: s.added_by_role_display_name,
      default_role: s.default_role,
      privileged: s.privileged,
      added_at: s.added_at,
      spotify_track_id: s.spotify_track_id,
      cover_url: s.cover_url_large || s.cover_url_300 || s.cover_url,
    });
  };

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
  // B4: re-add a removed (ENTFERNT) song - opens the user-select dialog first; the
  // old added_by user is preselected, "privileged" is possible
  const [readdTarget, setReaddTarget] = useState<AdminSong | null>(null);
  const [readdUser, setReaddUser] = useState("");
  const readd = useMutation({
    mutationFn: ({ id, userId }: { id: number; userId: number | null }) =>
      api.post(`/api/admin/playlist/songs/${id}/re-add`, { user_id: userId, override_comment: comment || undefined }),
    onSuccess: () => {
      refresh();
      setReaddTarget(null);
    },
    onError: (e: any) => setMessage(e.message),
  });
  const openReadd = (s: AdminSong) => {
    setReaddTarget(s);
    // B4: the old user is preselected (via added_by_user_id), privileged otherwise
    setReaddUser(s.added_by_user_id != null ? String(s.added_by_user_id) : "privileged");
  };
  // S1: hard-delete a removed (ENTFERNT) song permanently (with play history) -
  // forced confirm dialog first, like the play-stats clear
  const [hardTarget, setHardTarget] = useState<AdminSong | null>(null);
  const hardDelete = useMutation({
    mutationFn: (id: number) => api.del(`/api/admin/playlist/songs/${id}/hard`),
    onSuccess: () => {
      refresh();
      setHardTarget(null);
    },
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
  // D-487: mark the stored daemon waveform of a song for re-recording (invalidated);
  // the old wave stays visible until the song plays again
  const invalidateWaveform = useMutation({
    mutationFn: (id: number) => api.post(`/api/admin/playlist/songs/${id}/waveform/invalidate`, {}),
    onError: (e: any) => setMessage(e.message),
  });
  // D-495: invalidate ALL stored waveforms of the active event (daemon mode only)
  const [wfAllMessage, setWfAllMessage] = useState<string | null>(null);
  const invalidateAllWaveforms = useMutation({
    mutationFn: () => api.post("/api/admin/playlist/waveforms/invalidate", {}),
    onSuccess: (data: any) => setWfAllMessage(`Waveforms zur Neuaufzeichnung markiert (${data?.invalidated ?? 0}).`),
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
  // D-551..D-557: one button per shuffle mode next to the plain shuffle (auto-shuffle
  // stays plain random); the mode travels in the POST body
  const shuffleMode = useMutation({
    mutationFn: (mode: string) => api.post("/api/admin/playlist/shuffle", { mode }),
    onSuccess: (data: any) => {
      refresh();
      if (data && data.transfer_completed === false) {
        setMessage("Übertragung läuft beim nächsten Monitoring-Tick");
      }
    },
    onError: (e: any) => setMessage(e.message),
  });
  const SHUFFLE_MODES: { mode: string; label: string; testId: string }[] = [
    { mode: "camelot", label: "Camelot-Shuffle", testId: "camelot-shuffle-button" },
    { mode: "bpm_arc", label: "BPM-Bogen", testId: "bpm_arc-shuffle-button" },
    { mode: "energy", label: "Energie-Shuffle", testId: "energy-shuffle-button" },
    { mode: "level_gate", label: "Pegel-Shuffle", testId: "level_gate-shuffle-button" },
    { mode: "moshpit", label: "Moshpit", testId: "moshpit-shuffle-button" },
    { mode: "grumpy", label: "Grumpy-Shuffle", testId: "grumpy-shuffle-button" },
  ];
  // block 9: manual sync via POST /api/admin/playlist/sync (backend rate-limited)
  const [syncMessage, setSyncMessage] = useState<string | null>(null);
  const syncNow = useMutation({
    mutationFn: () => api.post("/api/admin/playlist/sync", {}),
    onSuccess: () => {
      refresh();
      setSyncMessage("Playlist synchronisiert.");
    },
    onError: (e: any) => setSyncMessage(e.message),
  });
  // D-605: clear all play stats of the active event (D-601 endpoint) - forced confirm
  // dialog first (D-602 helper), then POST, refresh and a message
  const [playStatsMessage, setPlayStatsMessage] = useState<string | null>(null);
  const [confirmClearStats, setConfirmClearStats] = useState(false);
  const clearPlayStats = useMutation({
    mutationFn: () => api.post("/api/admin/playlist/play-stats/clear", {}),
    onSuccess: (data: any) => {
      refresh();
      setPlayStatsMessage(`Play-Statistiken geleert (${data?.cleared ?? 0} Einträge).`);
    },
    onError: (e: any) => setPlayStatsMessage(e.message),
  });

  const p = view.data;

  const songActions = (s: AdminSong) => (
    <>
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
            // C10: below md the dropdown keeps a narrow, content-based width (capped in
            // vw) so the action buttons and the dropdown fit on one line
            className="max-w-[34vw] md:max-w-none"
          >
            <option value="">Nutzer zuordnen…</option>
            {users.data?.users?.map((u) => (
              <option key={u.id} value={u.id}>
                {/* E8: "Anzeigename (Benutzername)" */}
                {u.display_name || u.username} ({u.username})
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
      {/* D-487: re-record the stored waveform - only in daemon mode; shared songActions,
          so the button appears in the table and in the mobile cards alike */}
      {p?.waveform_source === "daemon" && (
        // D-605: softDanger look, the wave symbol (〰) signals the waveform directly; title unchanged
        <IconBtn testId={`waveform-reset-${s.id}`} title="Waveform neu aufzeichnen" softDanger onClick={() => invalidateWaveform.mutate(s.id)}>
          〰
        </IconBtn>
      )}
    </>
  );

  // B1: second line under the user - the add timestamp in parentheses (de-DE, e.g. "(14.12.2026, 06:39)")
  const addedAtLine = (s: AdminSong) => (
    <div className="text-xs text-neutral-400">({s.added_at ? formatDateTime(s.added_at) : "\u2013"})</div>
  );

  // B6: the user + role badge alone (mobile card line 4); the table cell adds the timestamp line
  const addedByBadge = (s: AdminSong) =>
    s.privileged ? (
      <>privileged</>
    ) : (
      <>
        {s.added_by}
        {s.added_by_role && s.added_by_role !== (p?.songs?.[0]?.default_role ?? "user") && (
          <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid={`role-badge-song-${s.id}`}>
            {s.added_by_role_display_name ?? s.added_by_role}
          </span>
        )}
      </>
    );

  const addedBy = (s: AdminSong) => (
    <>
      {addedByBadge(s)}
      {addedAtLine(s)}
    </>
  );

  // D-536: complete marker (coverage == 1.0, daemon mode only) as a badge in the
  // style of the role badges, next to the user line in the mobile card and the table row
  const completeBadge = (s: AdminSong) =>
    p?.waveform_source === "daemon" && s.waveform_complete ? (
      <span
        className="ml-1 whitespace-nowrap rounded bg-emerald-800 px-1 text-xs text-emerald-100"
        data-testid={`song-row-${s.id}-waveform-complete`}
        title="Aufnahme vollständig"
      >
        Vollständig
      </span>
    ) : null;

  // C8/C11: cover is always exactly 48x48 (h-12 w-12) from the 64x64 source (cover_url),
  // identical in table rows and mobile cards; no dynamic sizing on this page
  // D-458: the cover opens the song detail dialog (mobile card and table share this)
  const cover = (s: AdminSong) =>
    s.cover_url ? (
      <img
        src={s.cover_url}
        alt=""
        className="cover-img h-12 w-12 cursor-pointer rounded object-cover"
        data-testid={`cover-${s.id}`}
        onClick={() => openDetail(s)}
      />
    ) : null;

  return (
    <div className="space-y-4" data-testid="playlist-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Playlist direkt bearbeiten</h2>
        {p?.playlist?.name && (
          <div className="mb-2 text-sm" data-testid="playlist-info">
            Aktive Playlist: {p.playlist.name} · {p.playlist.public ? "öffentlich" : "PRIVAT · Warnung: Playlist muss öffentlich sein (ANF-007)"} ·{" "}
            {p.playlist.total_tracks ?? 0} Songs
          </div>
        )}
        {/* T5: the add row stacks vertically on phones (inputs never wider than the display) */}
        <div className="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-center">
          <Input
            placeholder="Track-Link oder ID"
            value={link}
            onChange={(e) => setLink(e.target.value)}
            data-testid="admin-link"
            className="w-full max-w-full md:w-auto"
          />
          {/* MOD-367: exactly one select, always visible; the privileged option replaces the old checkbox */}
          <Select
            value={assignedUser}
            onChange={(e) => setAssignedUser(e.target.value)}
            data-testid="add-user-select"
            className="w-full max-w-full md:w-auto"
          >
            <option value="">Nutzer wählen…</option>
            {users.data?.users?.map((u) => (
              <option key={u.id} value={u.id}>
                {/* E8: "Anzeigename (Benutzername)" */}
                {u.display_name || u.username} ({u.username})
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
        </div>
        {/* T5: shuffle buttons in their own row below the add row */}
        <div className="mt-2 flex flex-wrap gap-2" data-testid="shuffle-row">
          {/* T5: shuffle is emerald (primary); the toggle is emerald when An, neutral when Aus */}
          <Button variant="primary" onClick={() => shuffle.mutate()} disabled={shuffle.isPending} testId="shuffle-playlist">
            Shuffle
          </Button>
          {/* D-551..D-557: one button per shuffle mode with the mode in the POST body */}
          {SHUFFLE_MODES.map((m) => (
            <Button key={m.mode} variant="ghost" onClick={() => shuffleMode.mutate(m.mode)} disabled={shuffleMode.isPending} testId={m.testId}>
              {m.label}
            </Button>
          ))}
          <Button
            variant={p?.auto_shuffle ? "primary" : "ghost"}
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
                className="w-full max-w-full md:w-auto"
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
        {/* block 9: heading row with the sync button right-aligned (only with playlist.sync) */}
        <div className="mb-2 flex items-center justify-between">
          <h2 className="text-lg font-semibold">Songs</h2>
          <div className="flex items-center gap-2">
            {/* D-495: invalidate all waveforms - only in daemon mode, left of the other buttons */}
            {p?.waveform_source === "daemon" && (
              <Button variant="ghost" onClick={() => invalidateAllWaveforms.mutate()} disabled={invalidateAllWaveforms.isPending} testId="invalidate-all-waveforms">
                Waveforms invalidieren
              </Button>
            )}
            {/* D-605: clear play stats (D-601) - softDanger IconBtn with a stats icon;
                click opens the forced confirm dialog first */}
            <IconBtn
              testId="clear-play-stats"
              title="Play-Statistiken leeren (Plays und Partial Plays)"
              softDanger
              onClick={() => setConfirmClearStats(true)}
              disabled={clearPlayStats.isPending}
            >
              📊
            </IconBtn>
            {/* D-489/D-605: sync as 32x32 IconBtn with tooltip, now emerald (primary action);
                the canSync permission gate stays */}
            {canSync && (
              <IconBtn testId="sync-playlist" title="Synchronisieren" emerald onClick={() => syncNow.mutate()} disabled={syncNow.isPending}>
                ⇄
              </IconBtn>
            )}
          </div>
        </div>
        {syncMessage && <div className="mb-2 text-sm text-amber-400" data-testid="sync-message">{syncMessage}</div>}
        {wfAllMessage && <div className="mb-2 text-sm text-amber-400" data-testid="invalidate-all-waveforms-message">{wfAllMessage}</div>}
        {playStatsMessage && <div className="mb-2 text-sm text-amber-400" data-testid="play-stats-message">{playStatsMessage}</div>}
        {confirmClearStats && (
          // D-605 + D-602: forced confirm dialog over the shared helper before the POST
          <ConfirmDialog
            dialogKey="clear-play-stats"
            message="Play-Statistiken wirklich leeren? Plays und Partial Plays aller Songs der aktiven Veranstaltung werden auf 0 gesetzt."
            confirmLabel="Leeren"
            onConfirm={() => {
              setConfirmClearStats(false);
              clearPlayStats.mutate();
            }}
            onCancel={() => setConfirmClearStats(false)}
          />
        )}
        {/* D-104: the override comment sits directly under the heading, above the table and the mobile card list, full width */}
        <Input className="mb-2 w-full max-w-full" placeholder="Override-Kommentar (Pflicht bei Grenzwert-Übergehung)" value={comment} onChange={(e) => setComment(e.target.value)} data-testid="override-comment" />
        {/* B4: removed (ENTFERNT) songs render in their own section below the active list */}
        {(() => {
          const activeSongs = p?.songs?.filter((s) => !s.removed) ?? [];
          return isMobile ? (
          // T5: below md one card per song; all data-testids identical to the table variant
          <div className="space-y-2" data-testid="playlist-cards">
            {/* E8: mobile song cards use equal padding on every side (p-2), so the
                action buttons no longer stick to the card's bottom edge */}
            {activeSongs.map((s) => (
              <div key={s.id} className="space-y-1 rounded-lg border border-neutral-800 p-2" data-testid={`song-row-${s.id}`}>
                {/* B6: cover spans all text lines; duration + timestamp + user are own lines under the artist */}
                <div className="flex items-center gap-2">
                  <span className="shrink-0 self-center text-neutral-400">#{s.position}</span>
                  {cover(s)}
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-medium">{s.title}</div>
                    <div className="truncate text-sm text-neutral-400">{s.artist}</div>
                    <div className="text-xs text-neutral-400">
                      {formatDuration(s.duration_ms)} · {s.added_at ? formatDateTime(s.added_at) : "–"}
                    </div>
                    <div className="text-xs text-neutral-400">
                      {addedByBadge(s)}
                      {completeBadge(s)}
                    </div>
                  </div>
                </div>
                {/* MOD-395 (D-085): actions stay on one line; T5 adds the wrapper testid for both variants */}
                <div className="flex flex-wrap items-center gap-2" data-testid={`actions-${s.id}`}>
                  {songActions(s)}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <table className="w-full text-left text-sm" data-testid="playlist-table">
            <thead>
              <tr className="text-neutral-400">
                {/* T5: px-1.5 between all columns and py-0.5 vertical - also in the header row */}
                <th className="px-1.5 py-0.5">Pos</th>
                <th className="px-1.5 py-0.5">Cover</th>
                <th className="px-1.5 py-0.5">Titel</th>
                {/* B2: title and artist share the "Titel" column (artist as secondary second line) */}
                <th className="px-1.5 py-0.5">Länge</th>
                <th className="px-1.5 py-0.5">Hinzugefügt von</th>
                <th className="px-1.5 py-0.5">Aktionen</th>
              </tr>
            </thead>
            <tbody>
              {(p?.songs?.filter((s) => !s.removed) ?? []).map((s) => (
                <tr key={s.id} data-testid={`song-row-${s.id}`} className="border-b border-neutral-800 last:border-0">
                  <td className="px-1.5 py-0.5">{s.position}</td>
                  {/* C8: uniform 2px vertical padding per song row (py-0.5) */}
                  <td className="px-1.5 py-0.5">{cover(s)}</td>
                  {/* B2: one cell, title in line 1, artist secondary in line 2 */}
                  <td className="px-1.5 py-0.5">
                    <div>{s.title}</div>
                    <div className="text-neutral-400">{s.artist}</div>
                  </td>
                  <td className="px-1.5 py-0.5">{formatDuration(s.duration_ms)}</td>
                  <td className="px-1.5 py-0.5">
                    {addedBy(s)}
                    {completeBadge(s)}
                  </td>
                  {/* MOD-395 (D-085): no flex-wrap - actions and the user dropdown stay on one line;
                      all action buttons are exactly 32x32 px (IconBtn fixed h-8 w-8); T5: py-0.5 per row */}
                  <td className="whitespace-nowrap px-1.5 py-0.5">
                    <div className="flex items-center gap-2" data-testid={`actions-${s.id}`}>
                      {songActions(s)}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        );
        })()}
      </Card>

      {/* B4: removed (ENTFERNT) songs in their own section with a re-add button each;
          the button opens the user-select dialog (old user preselected, privileged possible) */}
      {(p?.songs?.some((s) => s.removed)) && (
        <Card>
          <h2 className="mb-2 text-lg font-semibold">Entfernt</h2>
          <ul className="space-y-1 text-sm" data-testid="removed-songs">
            {(p?.songs?.filter((s) => s.removed) ?? []).map((s) => (
              <li
                key={s.id}
                className="relative flex h-[72px] items-center gap-2 overflow-hidden rounded-lg bg-neutral-900/60 px-2 py-1 opacity-70"
                data-removed={true}
                data-testid={`removed-song-${s.id}`}
              >
                <span className="entfernt-stamp" data-testid={`removed-song-${s.id}-stamp`} aria-hidden="true">
                  ENTFERNT
                </span>
                {s.cover_url && <img src={s.cover_url} alt="" className="cover-img relative z-10 h-12 w-12 rounded object-cover" data-testid={`removed-cover-${s.id}`} />}
                <span className="relative z-10 min-w-0 flex-1">
                  <div className="truncate">{s.title}</div>
                  <div className="truncate text-neutral-400">{s.artist}</div>
                  <div className="truncate text-neutral-500">{formatDuration(s.duration_ms)}</div>
                </span>
                <Button testId={`readd-${s.id}`} onClick={() => openReadd(s)} disabled={readd.isPending}>
                  Erneut hinzufügen
                </Button>
                {/* S1: hard delete - only for removed rows, forced confirm dialog first */}
                <Button variant="danger" testId={`hard-delete-${s.id}`} onClick={() => setHardTarget(s)} disabled={hardDelete.isPending}>
                  Endgültig löschen
                </Button>
              </li>
            ))}
          </ul>
        </Card>
      )}

      {/* S1: hard-delete confirm dialog over the shared helper before the DELETE */}
      {hardTarget && (
        <ConfirmDialog
          dialogKey="hard-delete-song"
          message={`Song „${hardTarget.title}“ endgültig löschen? Der Song samt Wiedergabe-Verlauf wird dauerhaft entfernt und kann nicht wiederhergestellt werden.`}
          confirmLabel="Endgültig löschen"
          onConfirm={() => {
            setHardTarget(null);
            hardDelete.mutate(hardTarget.id);
          }}
          onCancel={() => setHardTarget(null)}
        />
      )}

      {/* B4: re-add dialog - user select (old user preselected) + privileged option */}
      {readdTarget && (
        <Dialog testId="readd-dialog" onClose={() => setReaddTarget(null)} className="w-96" closeTestId="readd-dialog-close">
          <h3 className="mb-2 text-lg font-semibold">Erneut hinzufügen: {readdTarget.title}</h3>
          <div className="mb-2 text-sm text-neutral-400">
            Budget wird normal abgerechnet. Nutzer wählen (alter Nutzer vorausgewählt):
          </div>
          <Select
            value={readdUser}
            onChange={(e) => setReaddUser(e.target.value)}
            data-testid="readd-user-select"
            className="mb-3 w-full"
          >
            <option value="privileged">privileged (kein Nutzerbudget)</option>
            {users.data?.users?.map((u) => (
              <option key={u.id} value={u.id}>
                {u.display_name || u.username} ({u.username})
              </option>
            ))}
          </Select>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" onClick={() => setReaddTarget(null)} testId="readd-cancel">
              Abbrechen
            </Button>
            <Button
              variant="primary"
              disabled={!readdUser || readd.isPending}
              onClick={() => readd.mutate({ id: readdTarget.id, userId: readdUser === "privileged" ? null : Number(readdUser) })}
              testId="readd-confirm"
            >
              Hinzufügen
            </Button>
          </div>
        </Dialog>
      )}

      {/* D-458: song detail dialog from the playlist covers */}
      {detail && <SongDetailDialog song={detail} onClose={() => setDetail(null)} />}
    </div>
  );
}
