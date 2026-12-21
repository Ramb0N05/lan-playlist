// D-446: song detail dialog - opened by clicking a cover (public queue cover-{position},
// large current cover current-cover-large, UserView my-song-cover-{id}, admin playlist
// cover-{id} mobile+table, admin monitoring monitoring-cover-large). D-458: position as
// "#{position} " prefix before the title, "Letzte Plays"/"Läuft voraussichtlich
// in" lines, user line with the queue badge logic; plays/partial-plays/last_plays/eta are
// fetched from the DB-only endpoint /api/public/songs/{song_id}/play-info when the song
// has an internal id (without song_id the play infos stay "-"). D-465: large centered
// square cover (side = min(300px, dialog inner width)), "Letzte Plays" as a bullet list
// with a single space between date and time, line order plays/partial/eta/last-plays.
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";
import { usePlayhead } from "../hooks/playhead";
import { usePlayheadEngrave } from "../hooks/playheadEngrave";
import { cardWaveform, useWaveformCacheSlice, useWaveforms } from "../hooks/waveforms";
import { Button, formatDuration } from "./ui";
import { Dialog } from "./Dialog";
import { Playhead } from "./Playhead";
import { PlayheadEngrave } from "./PlayheadEngrave";
import { WaveformDisplay } from "./WaveformDisplay";
import { FeatureIcon } from "./FeatureIcon";
import { copyText } from "../lib/clipboard";
import { cardCoverage } from "../lib/coverage";
import { exportWaveformJson } from "../lib/export";
import { formatDateTime } from "../lib/datetime";
import { catalogPriority, catalogColor } from "../lib/featureCatalog"; // PLG-ANF-011: dynamic catalog
import type { Tonality } from "../lib/tonality";
import { isRecordingActive } from "../lib/waveformLive";

export interface SongDetail {
  song_id: number | null;
  position: number | null; // B4: null for removed queue entries
  title: string;
  artist: string;
  duration_ms: number;
  added_by: string | null;
  added_by_role?: string | null;
  added_by_role_display_name?: string | null;
  default_role?: string | null;
  privileged: boolean;
  added_at: string | null;
  spotify_track_id: string | null;
  cover_url?: string | null;
  cover_url_300?: string | null;
  cover_url_large?: string | null; // D-513
}

interface PlayInfo {
  plays: number;
  partial_plays: number;
  last_plays: string[];
  eta_ms: number | null;
}

export function SongDetailDialog({ song, onClose }: { song: SongDetail; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  const trackUrl = song.spotify_track_id ? `https://open.spotify.com/track/${song.spotify_track_id}` : null;
  // D-513: large source first (smallest > 300 px), fallback cover_url_300 -> cover_url
  const cover = song.cover_url_large || song.cover_url_300 || song.cover_url || null;
  // D-458: play stats come from the DB-only play-info endpoint (replaces the charts
  // position match of D-446); without a song_id the query stays disabled and the
  // play infos render as "-"
  const playInfo = useQuery<PlayInfo>({
    queryKey: ["song-play-info", song.song_id],
    queryFn: () => api.get<PlayInfo>(`/api/public/songs/${song.song_id}/play-info`),
    enabled: song.song_id != null,
    refetchOnWindowFocus: false,
  });
  const plays = playInfo.data?.plays ?? null;
  const partialPlays = playInfo.data?.partial_plays ?? null;
  // D-494: the dialog fetches its waveform itself via the shared hook (single track id)
  // and reads the shared ["public-status"] query for live data (enabled: false -> pure
  // cache observer, the pages' pollers own the fetching); the progress comes from the
  // smoothed hook of D-488
  const statusData = useQuery<PublicStatus>({
    queryKey: ["public-status"],
    queryFn: () => api.get<PublicStatus>("/api/public/status"),
    enabled: false, // observe the shared cache only - never fetch from here
    staleTime: Infinity,
  }).data;
  const waveformMode = statusData?.waveform_source ?? "daemon"; // D-490 default
  // R2: in daemon mode the dialog shares the cards' waveform cache (same
  // ["waveforms", ...batch] keys via useWaveformCacheSlice) - no own batch fetch while the
  // track is already cached; only on a cache miss (e.g. a page that loads no waveforms) it
  // falls back to its own single-id batch, so the track is never fetched twice under
  // different queryKeys. Api mode keeps its own single all-ids request (small payloads).
  const cacheSlice = useWaveformCacheSlice(waveformMode === "daemon" ? (song.spotify_track_id ?? null) : null);
  const ownWaveforms = useWaveforms(
    song.spotify_track_id ? [song.spotify_track_id] : [],
    waveformMode !== "off" && (waveformMode !== "daemon" || !cacheSlice.found),
    waveformMode,
    statusData?.current?.spotify_track_id ?? null,
  );
  const waveforms = waveformMode === "daemon" && cacheSlice.found
    ? { data: cacheSlice.data, loadingIds: cacheSlice.loading && song.spotify_track_id ? [song.spotify_track_id] : [] }
    : ownWaveforms;
  const wfLoading = song.spotify_track_id ? waveforms.loadingIds.includes(song.spotify_track_id) : false;
  const wf = song.spotify_track_id
    ? cardWaveform(waveformMode, song.spotify_track_id, song.duration_ms, waveforms.data?.waveforms, statusData?.current ?? null, waveforms.data?.flags, waveforms.data?.invalidated)
    : null;
  // D-565: shared playhead hook - same rAF animation as the queue cards (useSmoothProgress inside)
  const { progressMs, percent: playheadPercentValue } = usePlayhead(statusData?.current ?? null);
  const isCurrent = !!statusData?.current && statusData.current.spotify_track_id === song.spotify_track_id;
  // D-626: laser-engraver overlay state (rendered next to the line in the waveform container)
  const engrave = usePlayheadEngrave(isCurrent ? statusData?.current ?? null : null);
  // D-499: total BPM of the song - live value for the currently playing song, else the
  // stored BPM from the waveforms endpoint's bpms map (daemon mode)
  const bpm =
    waveformMode === "daemon"
      ? isCurrent
        ? (statusData?.current?.waveform_bpm ?? null)
        : (waveforms.data?.bpms?.[song.spotify_track_id ?? ""] ?? null)
      : null;
  // D-515/D-519: tonality of the song - live value of the current song (api: Spotify
  // audio-features, daemon: daemon-reported), else the keys map of the endpoint
  const key: Tonality | null = isCurrent
    ? (statusData?.current?.waveform_key ?? waveforms.data?.keys?.[song.spotify_track_id ?? ""] ?? null)
    : (waveforms.data?.keys?.[song.spotify_track_id ?? ""] ?? null);
  // D-536: complete flag (coverage == 1.0, daemon mode only) - drives the emerald coverage
  // circle (D-575); a running recording is not complete
  const wfComplete = waveformMode === "daemon" ? (waveforms.data?.completes?.[song.spotify_track_id ?? ""] ?? false) : false;
  // D-575/D-579: coverage circle values via the shared lib/coverage.ts cardCoverage
  // helper - present is counted from the effectively stored wave (wf.values carries the
  // live override current.waveform_live for the current song), never from the play
  // frontier waveform_blocks_collected
  const { coverage, done: coverageDone, invalidated: coverageInvalidated, pulsing: coveragePulsing } = cardCoverage({
    totalBlocks: wf?.totalBlocks,
    durationMs: song.duration_ms,
    values: wf?.values ?? null,
    isCurrent,
    complete: wfComplete,
    invalidated: waveformMode === "daemon" ? (waveforms.data?.invalidated?.[song.spotify_track_id ?? ""] ?? false) : false, // D-623
    recordMode: isCurrent ? (statusData?.current?.waveform_record_mode ?? null) : null,
    // B2: while the current song records, coverage follows the play frontier
    recordingActive: isCurrent && isRecordingActive(statusData?.current ?? null),
    blocksCollected: isCurrent ? (statusData?.current?.waveform_blocks_collected ?? null) : null,
  });
  // D-549: energy score - live value of the current song, else the energies map (daemon mode only)
  const wfEnergy =
    waveformMode === "daemon"
      ? isCurrent
        ? (statusData?.current?.waveform_energy ?? null)
        : (waveforms.data?.energies?.[song.spotify_track_id ?? ""] ?? null)
      : null;
  // D-565: percent comes from the shared usePlayhead hook (playheadPercent, clamped 0..100)
  const playheadPct = isCurrent && song.duration_ms > 0 ? playheadPercentValue : null;
  // D-578: distinct feature flags present in the song's flag data, ordered by the
  // runtime catalog priority (PLG-ANF-011); null flag data or no flags -> no legend
  const legendFlags = useMemo(() => {
    if (!wf?.flags) return [];
    const present = new Set<string>();
    for (const v of Object.values(wf.flags)) {
      if (Array.isArray(v)) for (const f of v) present.add(f);
    }
    return catalogPriority().filter((f) => present.has(f));
  }, [wf?.flags]);
  // D-475 (aendert D-465): exactly one space between date and time (no comma) via the
  // shared helper, one bullet per timestamp
  const lastPlays = (playInfo.data?.last_plays ?? []).map((t) => formatDateTime(t));
  const etaMs = playInfo.data?.eta_ms ?? null;

  const copyLink = async () => {
    if (!trackUrl) return;
    const ok = await copyText(trackUrl);
    setCopied(ok);
    if (ok) setTimeout(() => setCopied(false), 2000);
  };

  return (
    // D-602: shared dialog helper; D-577 sizing kept (mobile fullscreen, desktop centered
    // max-w-5xl), all testids unchanged, backdrop click closes
    <Dialog
      testId="song-detail-dialog"
      onClose={onClose}
      size="maximizedMobile"
      closeTestId="song-detail-close"
      className="space-y-1 text-sm"
    >
      {/* D-458: position as "#{position} " prefix directly before the title */}
          <h2 className="mb-2 text-lg font-semibold" data-testid="song-detail-title">{song.position != null ? `#${song.position} ` : ""}{song.title}</h2>
          {/* D-465: large cover, horizontally centered, always square, side = min(300px,
              dialog inner width); fixed 16px gap to the text below */}
          {cover && (
            <img
              src={cover}
              alt=""
              className="cover-img mx-auto mb-4 block aspect-square rounded object-cover"
              style={{ width: "min(300px, 100%)" }}
              data-testid="song-detail-cover"
            />
          )}
          {/* D-494 + D-500: full waveform of the song directly under the cover (before the
              text details), same pipeline as the cards (normalize, raw 100 ms blocks per
              D-504, mode off -> no waveform); for the currently playing song a live
              position marker sits on the wave (no text) */}
          {waveformMode !== "off" && (wf?.values || wfLoading) && (
            <div className="relative mb-4 h-16 w-full overflow-hidden rounded" data-testid="song-detail-waveform">
              {/* D-541: bars + badge row via the shared WaveformDisplay helper (same testids) */}
              <WaveformDisplay
                values={wf?.values ?? null}
                loading={wfLoading}
                testId="song-detail-waveform-bars"
                totalBlocks={wf?.totalBlocks}
                live={isCurrent && isRecordingActive(statusData?.current ?? null)}
                tonality={key}
                bpm={bpm}
                energy={wfEnergy}
                badgesDesktopOnly={false}
                // D-544: badges pulse only while the current song records in initial/full_revalidation
                pulse={
                  isCurrent &&
                  (statusData?.current?.waveform_record_mode === "initial" ||
                    statusData?.current?.waveform_record_mode === "full_revalidation")
                }
                keyTestId="song-detail-waveform-key"
                bpmTestId="song-detail-waveform-bpm"
                energyTestId="song-detail-waveform-energy"
                featureFlags={wf?.flags ?? null}
                // D-575: coverage circle rendered by the shared WaveformDisplay, visible on
                // ALL viewports (no hidden md:flex - changed from the desktop-only variant);
                // number 0..99, check mark at 100%/completed, red pulse while recording
                coverage={coverage}
                coverageDone={coverageDone}
                coverageInvalidated={coverageInvalidated}
                coveragePulsing={coveragePulsing}
                coverageTestId="song-detail-waveform-coverage"
                // D-584: waveform JSON export button next to the coverage circle (all
                // viewports in the dialog, like the circle); only when waveform data exists
                onExportWaveform={wf?.values && song.spotify_track_id ? () => void exportWaveformJson(song.spotify_track_id!) : undefined}
                exportTestId={wf?.values && song.spotify_track_id ? "song-detail-waveform-export" : undefined}
              />
              {playheadPct !== null && <Playhead variant="line" percent={playheadPct} testId="song-detail-playhead" />}
              {isCurrent && engrave?.active && <PlayheadEngrave state={engrave} testId="song-detail-playhead-engrave" />}
            </div>
          )}
          {/* D-578: centered horizontal legend of the song's feature flags directly under
              the waveform container - one entry "{icon} {flag name}" per distinct flag
              (catalog priority order), icon SVG plus the name in the feature color;
              no flags / no flag data -> no legend */}
          {waveformMode !== "off" && wf?.values && legendFlags.length > 0 && (
            <div className="mb-4 flex flex-wrap items-center justify-center gap-x-4 gap-y-1" data-testid="song-detail-feature-legend">
              {legendFlags.map((flag) => (
                <span
                  key={flag}
                  className="flex items-center gap-1 text-xs font-semibold"
                  style={{ color: catalogColor(flag) }}
                  data-testid={`song-detail-feature-legend-${flag}`}
                >
                  {/* D-583: legend icons are 32x32 px (h-8 w-8, still square via equal classes) */}
                  <svg viewBox="0 0 100 100" className="h-8 w-8 shrink-0" aria-hidden="true">
                    <FeatureIcon flag={flag} x={0} y={0} size={100} />
                  </svg>
                  {flag}
                </span>
              ))}
            </div>
          )}
          <div data-testid="song-detail-artist">{song.artist}</div>
          <div data-testid="song-detail-duration">Dauer: {formatDuration(song.duration_ms)}</div>
          <div data-testid="song-detail-user">
            {song.privileged ? (
              <span className="whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid="privileged-badge-song-detail">
                Privileged (kein Nutzer)
              </span>
            ) : (
              <>
                Von: {song.added_by ?? "–"}
                {song.added_by_role && song.added_by_role !== song.default_role && (
                  <span className="ml-1 whitespace-nowrap rounded bg-indigo-800 px-1 text-xs" data-testid="role-badge-song-detail">
                    {song.added_by_role_display_name ?? song.added_by_role}
                  </span>
                )}
              </>
            )}
          </div>
          <div data-testid="song-detail-added-at">
            Zugabe-Zeitpunkt: {song.added_at ? formatDateTime(song.added_at) : "–"}
          </div>
          <div data-testid="song-detail-plays">Plays: {plays ?? "–"}</div>
          <div data-testid="song-detail-partial-plays">Partial-Plays: {partialPlays ?? "–"}</div>
          {/* D-458/D-465: "-" when eta_ms is null; line order plays, partial, eta, last plays */}
          <div data-testid="song-detail-eta">Läuft voraussichtlich in: {etaMs != null ? formatDuration(etaMs) : "–"}</div>
          {/* D-465: up to 3 play timestamps as a bullet list, date and time separated by exactly one space */}
          <div data-testid="song-detail-last-plays">
            Letzte Plays:{" "}
            {lastPlays.length ? (
              <ul className="list-disc pl-5">
                {lastPlays.map((p) => (
                  <li key={p}>{p}</li>
                ))}
              </ul>
            ) : (
              "–"
            )}
          </div>
          {trackUrl && (
            <div className="flex flex-wrap items-center gap-2 pt-1" data-testid="song-detail-link-box">
              <a href={trackUrl} target="_blank" rel="noreferrer" className="text-emerald-400 underline" data-testid="song-detail-link">
                Track auf Spotify öffnen
              </a>
              <Button variant="ghost" onClick={copyLink} testId="copy-song-link">
                {copied ? "Link kopiert!" : "Link kopieren"}
              </Button>
            </div>
          )}
    </Dialog>
  );
}
