// ANF-060..062: user view - budget, reset time, own songs, search/link submit, password change.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { useDebouncedValue } from "../hooks/debounce";
import { cardWaveform, useWaveforms, WAVEFORM_GROW_REFETCH_MIN_MS } from "../hooks/waveforms";
import { useStatusStream } from "../hooks/liveStream";
import { statusRefetchInterval, usePollingQuery, useSongChangePrewarm } from "../hooks/polling";
import { usePlayhead } from "../hooks/playhead";
import { usePlayheadEngrave } from "../hooks/playheadEngrave";
import type { MeOverview, PublicStatus, SearchResult } from "../api/types";
import { ResetSourceAttribution, SpotifyAttribution } from "../components/Attribution";
import { cardCoverage } from "../lib/coverage";
import { isRecordingActive } from "../lib/waveformLive";
import { waveformBatchPredicate } from "../lib/waveformInvalidate";
import { resetModeLabel } from "../lib/resetModes";
import { formatDateTime } from "../lib/datetime";
import { applyTheme, DEFAULT_THEME, type ThemePlugin } from "../lib/theme";
import { useFeatureCatalog } from "../hooks/featureCatalog";
import { QueueSongCard, useQueueWipe, type QueueSongItem } from "../components/QueueSongCard";
import { SongDetailDialog, type SongDetail } from "../components/SongDetailDialog";
import { Button, Card, IconBtn, Input, formatDuration, formatSec } from "../components/ui";
import { useFeaturesVisible } from "../hooks/featuresVisible";

// MOD-381/D-076: search debounce 400 ms, minimum 3 trimmed chars, 5 min identical-query cache
const SEARCH_DEBOUNCE_MS = 400;
const SEARCH_MIN_LENGTH = 3;
const SEARCH_STALE_TIME_MS = 300_000;

export function UserView() {
  const queryClient = useQueryClient();
  const overview = usePollingQuery<MeOverview>(["me-overview"], "/api/me/overview");
  const me = usePollingQuery<{ display_name?: string; theme?: string }>(["me"], "/api/auth/me", { refetchInterval: false });
  // D-603: per-user feature-icon visibility for the "Meine Songs" cards (persisted via /api/me)
  const { featuresVisible, toggleFeaturesVisible } = useFeaturesVisible();
  // E6: same status stream as Public Home (shared query cache, D-492 adaptive poll) so
  // the current-song highlight appears with the same latency as in the public queue
  const status = usePollingQuery<PublicStatus>(["public-status"], "/api/public/status", { refetchInterval: statusRefetchInterval });
  // D-453: batched waveform request for all own songs; D-470: no fetch in mode "off"
  const waveformMode = status.data?.waveform_source ?? "daemon"; // D-490: backend default is daemon
  // D-506: live position + waveform blocks arrive via SSE in daemon mode (poll stays 5 s)
  useStatusStream(waveformMode === "daemon");
  // W1: daemon mode loads waveforms in batches (current song first); loadingIds feeds the per-card placeholder
  const waveforms = useWaveforms(overview.data?.songs?.map((s) => s.spotify_track_id) ?? [], waveformMode !== "off", waveformMode, status.data?.current?.spotify_track_id ?? null);
  // D-565: shared playhead hook (same rAF animation as PublicHome and the dialog)
  const engrave = usePlayheadEngrave(status.data?.current ?? null); // D-626
  const { progressMs } = usePlayhead(status.data?.current ?? null);
  // D-585: same early song-change prewarm as PublicHome (one-shot refetch at the expected
  // song end + safety net) so the playhead switches without a visible pause here too
  useSongChangePrewarm(status.data, status.refetch);
  const { exitingBar } = useQueueWipe(overview.data?.songs, status.data?.current?.song_id ?? null, progressMs);
  // D-486: on a song change (incl. "song playing" -> "no song") invalidate the shared
  // waveform queries so a finalized daemon recording shows without a reload (same prefix
  // as PublicHome - one invalidation covers both pages)
  // D-636 (aendert D-486): like PublicHome (D-628) only the batches containing the PREVIOUS
  // song are invalidated - a global invalidation also refetched the new song's batch while
  // its live wave is growing, causing visible waveform reloads on every song change
  const prevWaveTrackRef = useRef<string | null>(null);
  useEffect(() => {
    const tid = status.data?.current?.spotify_track_id ?? null;
    const prev = prevWaveTrackRef.current;
    prevWaveTrackRef.current = tid;
    if (prev !== null && prev !== tid) {
      queryClient.invalidateQueries({
        queryKey: ["waveforms"],
        predicate: waveformBatchPredicate(prev),
      });
    }
  }, [status.data?.current?.spotify_track_id, queryClient]);
  // D-493: controlled waveform refetch while the current song records (same rule as
  // PublicHome - gate checked on a 1 s timer, invalidate at most every 5 s)
  const wfGrowRef = useRef({ at: 0, seen: -1 });
  useEffect(() => {
    const cur = status.data?.current;
    if (waveformMode !== "daemon" || !cur?.spotify_track_id) return;
    const st = cur.waveform_recording_status;
    if (st !== "growing" && st !== "partial") return;
    const id = setInterval(() => {
      const c = queryClient.getQueryData<PublicStatus>(["public-status"])?.current;
      // D-503/D-506: blocks_collected is the play frontier (0 without a session); the
      // growth signal for the controlled refetch is the number of live 100 ms values
      const blocks = Object.keys(c?.waveform_live ?? {}).length;
      const now = Date.now();
      const ref = wfGrowRef.current;
      if (blocks > ref.seen && now - ref.at >= WAVEFORM_GROW_REFETCH_MIN_MS) {
        wfGrowRef.current = { at: now, seen: blocks };
        queryClient.invalidateQueries({ queryKey: ["waveforms"] });
      }
    }, 1_000);
    return () => clearInterval(id);
  }, [waveformMode, status.data?.current?.spotify_track_id, status.data?.current?.waveform_recording_status, queryClient]);
  useEffect(() => {
    if (me.data?.display_name !== undefined) setDisplayName(me.data.display_name ?? "");
  }, [me.data?.display_name]);
  const [query, setQuery] = useState("");
  const [link, setLink] = useState("");
  const [searchOffset, setSearchOffset] = useState("0");
  const [oldPw, setOldPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [newPwRepeat, setNewPwRepeat] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  // D-458: song detail dialog from "Meine Songs" covers (my-song-cover-{id})
  const [detail, setDetail] = useState<SongDetail | null>(null);
  const openDetail = (s: NonNullable<MeOverview["songs"]>[number]) => {
    setDetail({
      song_id: s.id,
      position: s.position,
      title: s.title,
      artist: s.artist,
      duration_ms: s.duration_ms,
      added_by: s.added_by ?? null,
      added_by_role: s.added_by_role ?? null,
      added_by_role_display_name: s.added_by_role_display_name ?? null,
      default_role: s.default_role ?? null,
      privileged: false,
      added_at: s.added_at ?? null,
      spotify_track_id: s.spotify_track_id,
      cover_url: s.cover_url_large || s.cover_url_300 || s.cover_url,
    });
  };

  const debouncedQuery = useDebouncedValue(query, SEARCH_DEBOUNCE_MS);
  const search = usePollingQuery<SearchResult>(
    ["search", debouncedQuery, searchOffset],
    `/api/search?q=${encodeURIComponent(debouncedQuery)}&offset=${Number(searchOffset)}`,
    { enabled: debouncedQuery.trim().length >= SEARCH_MIN_LENGTH, refetchInterval: false, staleTime: SEARCH_STALE_TIME_MS },
  );

  const submit = useMutation({
    mutationFn: (body: { spotify_track_id?: string; link?: string }) => api.post("/api/me/songs", body),
    onSuccess: () => {
      setMessage("Song hinzugefügt.");
      setLink("");
      queryClient.invalidateQueries({ queryKey: ["me-overview"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  const removeSong = useMutation({
    mutationFn: (id: number) => api.del(`/api/me/songs/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["me-overview"] }),
    onError: (e: any) => setMessage(e.message),
  });

  const changePw = useMutation({
    mutationFn: (body: { old_password: string; new_password: string; new_password_repeat: string }) => api.post("/api/auth/password", body),
    onSuccess: () => {
      setMessage("Passwort geändert.");
      setOldPw("");
      setNewPw("");
      setNewPwRepeat("");
    },
    onError: (e: any) => setMessage(e.message),
  });

  const setProfile = useMutation({
    mutationFn: (body: { display_name: string }) => api.put("/api/me/profile", body),
    onSuccess: () => {
      setMessage("Anzeigename gespeichert.");
      queryClient.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  // D-452 + D-622: per-user theme as a theme plugin id - switch applies immediately
  // (no reload), then persists via PUT; the buttons come from the enabled theme plugins
  const featureCatalog = useFeatureCatalog();
  const catalogThemes: ThemePlugin[] = featureCatalog.data?.themes ?? [];
  const [theme, setTheme] = useState<string>(DEFAULT_THEME);
  useEffect(() => {
    if (me.data?.theme) setTheme(me.data.theme);
  }, [me.data?.theme]);
  const setThemeMutation = useMutation({
    mutationFn: (t: string) => api.put("/api/me/theme", { theme: t }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["me"] }),
    onError: (e: any) => setMessage(e.message),
  });
  // D-533 (render performance): per-track waveform values + stable testIds/actions are
  // derived once per data change, so the memoized cards only re-render when their own
  // props change (progress frames touch only the current card)
  const wfByTrack = useMemo(() => {
    const m = new Map<string, ReturnType<typeof cardWaveform>>();
    for (const song of overview.data?.songs ?? []) {
      if (song.spotify_track_id) m.set(song.spotify_track_id, cardWaveform(waveformMode, song.spotify_track_id, song.duration_ms, waveforms.data?.waveforms, status.data?.current ?? null, waveforms.data?.flags, waveforms.data?.invalidated));
    }
    return m;
  }, [waveformMode, waveforms.data, status.data?.current, overview.data?.songs]);
  // D-629: "recording active" = a record mode is reported, independent of the row status
  const currentSong = status.data?.current ?? null;
  const liveTrackId = currentSong && isRecordingActive(currentSong) ? currentSong.spotify_track_id : null;
  const testIdsById = useMemo(() => {
    const m = new Map<number, { row: string; cover: string; progress: string; bar: string }>();
    for (const song of overview.data?.songs ?? []) {
      m.set(song.id, { row: `my-song-item-${song.id}`, cover: `my-song-cover-${song.id}`, progress: `my-song-progress-${song.id}`, bar: "my-song-progress-bar" });
    }
    return m;
  }, [overview.data?.songs]);
  const actionsById = useMemo(() => {
    const m = new Map<number, ReactNode>();
    for (const song of overview.data?.songs ?? []) {
      m.set(
        song.id,
        song.removable ? (
          <Button variant="danger" onClick={() => removeSong.mutate(song.id)} testId={`remove-${song.id}`}>
            Entfernen
          </Button>
        ) : undefined,
      );
    }
    return m;
  }, [overview.data?.songs, removeSong]);
  const openDetailCb = useCallback((item: QueueSongItem) => openDetail(item as NonNullable<MeOverview["songs"]>[number]), []);
  const selectTheme = (t: string) => {
    setTheme(t);
    applyTheme(t, catalogThemes); // immediate effect without reload
    setThemeMutation.mutate(t);
  };

  const o = overview.data;
  return (
    <div className="mx-auto max-w-5xl space-y-4 p-4" data-testid="user-view">
      <h1 className="text-2xl font-bold">Meine Übersicht</h1>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Mein Budget</h2>
        <div className="space-y-1 text-sm" data-testid="budget-box">
          <div data-testid="budget-remaining">Restbudget heute: {o ? formatSec(o.budget_remaining_sec) : "–"}</div>
          <div data-testid="next-reset">
            Nächster Reset: {o?.next_reset_ts ? formatDateTime(o.next_reset_ts) : "–"}
            {/* D-443: same shared dropdown label as on the public page (mode from the polled public status) */}
            <ResetSourceAttribution label={resetModeLabel(status.data?.sunrise_source)} />
          </div>
          <div data-testid="gaming-status">
            Gaming-Session bestätigt: {o?.gaming_done ? "ja" : "nein"} · Bonus beansprucht: {o?.bonus_claimed ? "ja" : "nein"}
          </div>
        </div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Song einreichen</h2>
        {/* MOD-376: one uniform layout pattern (flex flex-col gap-2) per card, full-width inputs */}
        <div className="flex flex-col gap-2">
          <Input
            className="w-full"
            placeholder="Spotify-Suche…"
            value={query}
            data-testid="search-field"
            onChange={(e) => {
              setQuery(e.target.value);
              setSearchOffset("0");
            }}
          />
          {search.isError && (
            <div className="text-sm text-amber-400" data-testid="search-error">
              {(search.error as Error)?.message ?? "Suche fehlgeschlagen"}
            </div>
          )}
          {search.data?.items?.length ? (
            <ul className="space-y-1 text-sm" data-testid="search-results">
              {search.data.items.map((t) => (
                <li key={t.id} className="flex items-center justify-between gap-2">
                  {/* MOD-396 (D-086): cover left of the text, same 32x32 pattern as the queue covers */}
                  <span className="flex items-center gap-2">
                    {t.cover_url && (
                      <img src={t.cover_url} alt="" className="cover-img h-8 w-8 shrink-0 rounded object-cover" data-testid={`search-cover-${t.id}`} />
                    )}
                    <span>
                      {t.title} · {t.artist} ({formatDuration(t.duration_ms)})
                    </span>
                  </span>
                  {/* MOD-397 (D-087): already contained -> disabled "In Playlist" */}
                  <Button onClick={() => submit.mutate({ spotify_track_id: t.id })} disabled={t.in_playlist} testId={`add-${t.id}`}>
                    {t.in_playlist ? "In Playlist" : "Hinzufügen"}
                  </Button>
                </li>
              ))}
              <li className="flex gap-2">
                <Button disabled={Number(searchOffset) === 0} onClick={() => setSearchOffset(String(Math.max(0, Number(searchOffset) - 10)))}>
                  Zurück
                </Button>
                <Button
                  disabled={Number(searchOffset) + 10 >= (search.data?.total ?? 0)}
                  onClick={() => setSearchOffset(String(Number(searchOffset) + 10))}
                  testId="search-next"
                >
                  Weiter
                </Button>
              </li>
            </ul>
          ) : null}
          <Input
            className="w-full"
            placeholder="Spotify-Track-Link (open.spotify.com/track/… oder spotify:track:…)"
            value={link}
            data-testid="link-field"
            onChange={(e) => setLink(e.target.value)}
          />
          <Button onClick={() => submit.mutate({ link })} disabled={!link} testId="link-submit">
            Link einreichen
          </Button>
          {message && <div className="text-sm text-amber-400" data-testid="user-message">{message}</div>}
        </div>
      </Card>

      <Card>
        {/* D-603: feature-icon toggle right next to the heading in the same row */}
        <div className="mb-2 flex items-center justify-between gap-2">
          <h2 className="text-lg font-semibold">Meine Songs</h2>
          <IconBtn
            testId="toggle-features-my-songs"
            title={featuresVisible ? "Feature-Icons ausblenden" : "Feature-Icons anzeigen"}
            onClick={toggleFeaturesVisible}
            emerald={featuresVisible}
          >
            {featuresVisible ? "👁" : "🙈"}
          </IconBtn>
        </div>
        {/* E6: "Meine Songs" uses the exact queue-card design of the public page
            (cover, title, artist, duration · timestamp) - only without the user line;
            a currently playing own song gets the same highlight + wipe animation */}
        <ul className="space-y-1 text-sm" data-testid="my-songs">
          {o?.songs?.length ? (
            o.songs.map((s) => {
              const isCurrent = !!status.data?.current && status.data.current.song_id !== null && status.data.current.song_id === s.id;
              // D-533: waveform from the memoized per-track map (stable reference between frames)
              const wf = s.spotify_track_id ? wfByTrack.get(s.spotify_track_id) : undefined;
              // W1: per-card loading placeholder while this track's batch is still fetching
              const wfLoading = s.spotify_track_id ? waveforms.loadingIds.includes(s.spotify_track_id) : false;
              // D-499: BPM badge (daemon mode) - live value for the current song, else the stored BPM
              const wfBpm =
                waveformMode === "daemon" && status.data?.current && status.data.current.spotify_track_id === s.spotify_track_id
                  ? (status.data.current.waveform_bpm ?? null)
                  : (waveforms.data?.bpms?.[s.spotify_track_id] ?? null);
              // D-515/D-519: Camelot key badge - live value of the current song (api: Spotify
              // audio-features, daemon: daemon-reported), else the keys map of the endpoint
              const wfKey =
                status.data?.current && status.data.current.spotify_track_id === s.spotify_track_id
                  ? (status.data.current.waveform_key ?? waveforms.data?.keys?.[s.spotify_track_id] ?? null)
                  : (waveforms.data?.keys?.[s.spotify_track_id] ?? null);
              // D-549: energy badge - live value of the current song from the status, else the energies map
              const wfEnergy =
                waveformMode === "daemon"
                  ? isCurrent && status.data?.current && status.data.current.spotify_track_id === s.spotify_track_id
                    ? (status.data.current.waveform_energy ?? null)
                    : (waveforms.data?.energies?.[s.spotify_track_id] ?? null)
                  : null;
              // D-575/D-579: per-card coverage (lib/coverage.ts cardCoverage) - present
              // counted from the effectively stored wave (wf.values), not the play frontier;
              // replaces the D-536 marker
              const cov = cardCoverage({
                totalBlocks: wf?.totalBlocks,
                durationMs: s.duration_ms,
                values: wf?.values ?? null,
                isCurrent,
                complete: waveforms.data?.completes?.[s.spotify_track_id ?? ""] ?? false,
                invalidated: waveforms.data?.invalidated?.[s.spotify_track_id ?? ""] ?? false, // D-623
                recordMode: isCurrent ? (status.data?.current?.waveform_record_mode ?? null) : null,
                // B2: while the current song records, coverage follows the play frontier
                recordingActive: isCurrent && isRecordingActive(status.data?.current ?? null),
                blocksCollected: isCurrent ? (status.data?.current?.waveform_blocks_collected ?? null) : null,
              });
              return (
                <QueueSongCard
                  key={s.id}
                  item={s}
                  isCurrent={isCurrent}
                  progressMs={isCurrent ? progressMs : 0}
                  engrave={isCurrent ? engrave : null}
                  wipeOutWidthPct={exitingBar && exitingBar.position === s.position ? exitingBar.widthPct : null}
                  showWaveform={waveformMode !== "off"}
                  waveform={wf?.values ?? null}
                  waveformLoading={wfLoading}
                  waveformTotalBlocks={wf?.totalBlocks}
                  waveformLive={isCurrent && liveTrackId === s.spotify_track_id}
                  waveformBpm={wfBpm}
                  waveformKey={wfKey}
                  waveformCoverage={cov.coverage}
                  waveformCoverageDone={cov.done}
                  waveformCoverageInvalidated={cov.invalidated}
                  waveformCoveragePulsing={cov.pulsing}
                  waveformEnergy={wfEnergy}
                  waveformFlags={wf?.flags ?? null}
                  featuresVisible={featuresVisible}
                  // D-544: badges pulse only while the current song records in initial/full_revalidation
                  waveformPulse={
                    isCurrent &&
                    (status.data?.current?.waveform_record_mode === "initial" ||
                      status.data?.current?.waveform_record_mode === "full_revalidation")
                  }
                  onCoverClick={openDetailCb}
                  actions={actionsById.get(s.id)}
                  testIds={testIdsById.get(s.id) ?? { row: `my-song-item-${s.id}`, cover: `my-song-cover-${s.id}`, progress: `my-song-progress-${s.id}`, bar: "my-song-progress-bar" }}
                />
              );
            })
          ) : (
            <li>Keine eigenen Songs.</li>
          )}
        </ul>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Anzeigename</h2>
        <div className="flex flex-wrap items-center gap-2" data-testid="display-name-box">
          <Input placeholder="Anzeigename (optional)" value={displayName} onChange={(e) => setDisplayName(e.target.value)} data-testid="display-name" />
          <Button onClick={() => setProfile.mutate({ display_name: displayName })} testId="display-name-save">
            Anzeigename speichern
          </Button>
        </div>
        <div className="mt-1 text-xs text-neutral-500">Fallback: dein Benutzername</div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Design</h2>
        {/* D-452 + D-622: one button per enabled theme plugin, the active theme
            highlighted; switch is immediate */}
        <div className="flex flex-wrap gap-2" data-testid="design-box">
          {catalogThemes.map((t) => (
            <Button key={t.plugin} variant={theme === t.plugin ? "primary" : "ghost"} onClick={() => selectTheme(t.plugin)} testId={`theme-${t.plugin}`}>
              {t.name ?? t.plugin}
            </Button>
          ))}
        </div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Passwort ändern</h2>
        {/* MOD-376: same uniform layout pattern as the "Song einreichen" card */}
        <div className="flex flex-col gap-2" data-testid="password-box">
          <Input className="w-full" type="password" placeholder="Altes Passwort" value={oldPw} onChange={(e) => setOldPw(e.target.value)} data-testid="old-password" />
          <Input className="w-full" type="password" placeholder="Neues Passwort" value={newPw} onChange={(e) => setNewPw(e.target.value)} data-testid="new-password" />
          <Input className="w-full" type="password" placeholder="Neues Passwort wiederholen" value={newPwRepeat} onChange={(e) => setNewPwRepeat(e.target.value)} data-testid="new-password-repeat" />
          <div className="text-xs text-neutral-500" data-testid="password-rules">Passwort-Regeln: mindestens 8 Zeichen; Wiederholung muss exakt übereinstimmen</div>
          <Button
            onClick={() => changePw.mutate({ old_password: oldPw, new_password: newPw, new_password_repeat: newPwRepeat })}
            disabled={!oldPw || !newPw || newPw !== newPwRepeat}
            testId="password-change"
          >
            Passwort speichern
          </Button>
          {newPw && newPwRepeat && newPw !== newPwRepeat && (
            <div className="text-sm text-red-400" data-testid="password-mismatch">Die Passwörter stimmen nicht überein</div>
          )}
        </div>
      </Card>

      <footer>
        <SpotifyAttribution />
      </footer>

      {/* D-458: song detail dialog from "Meine Songs" covers */}
      {detail && <SongDetailDialog song={detail} onClose={() => setDetail(null)} />}
    </div>
  );
}
