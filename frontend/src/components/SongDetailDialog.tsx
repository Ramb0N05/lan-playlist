// D-446: song detail dialog - opened by clicking a cover (public queue cover-{position},
// large current cover current-cover-large, UserView my-song-cover-{id}, admin playlist
// cover-{id} mobile+table, admin monitoring monitoring-cover-large). D-458: position as
// "#{position} " prefix before the title, "Letzte Plays"/"Läuft voraussichtlich
// in" lines, user line with the queue badge logic; plays/partial-plays/last_plays/eta are
// fetched from the DB-only endpoint /api/public/songs/{song_id}/play-info when the song
// has an internal id (without song_id the play infos stay "-"). D-465: large centered
// square cover (side = min(300px, dialog inner width)), "Letzte Plays" as a bullet list
// with a single space between date and time, line order plays/partial/eta/last-plays.
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";
import { usePlayhead } from "../hooks/playhead";
import { cardWaveform, useWaveforms } from "../hooks/waveforms";
import { Button, Card, formatDuration } from "./ui";
import { Playhead } from "./Playhead";
import { WaveformDisplay } from "./WaveformDisplay";
import { copyText } from "../lib/clipboard";
import { countPresentBlocks, coveragePercent, expectedBlockCount } from "../lib/coverage";
import { formatDateTime } from "../lib/datetime";
import type { Tonality } from "../lib/tonality";

export interface SongDetail {
  song_id: number | null;
  position: number;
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
  const waveforms = useWaveforms(song.spotify_track_id ? [song.spotify_track_id] : [], waveformMode !== "off");
  const wf = song.spotify_track_id
    ? cardWaveform(waveformMode, song.spotify_track_id, song.duration_ms, waveforms.data?.waveforms, statusData?.current ?? null, waveforms.data?.flags)
    : null;
  // D-565: shared playhead hook - same rAF animation as the queue cards (useSmoothProgress inside)
  const { progressMs, percent: playheadPercentValue } = usePlayhead(statusData?.current ?? null);
  const isCurrent = !!statusData?.current && statusData.current.spotify_track_id === song.spotify_track_id;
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
  // D-575: coverage in percent - expected = ceil(duration_ms/100) (= wf.totalBlocks), present =
  // live waveform_blocks_collected of the current song, else the non-null values of the wave
  const expectedBlocks = wf?.totalBlocks ?? expectedBlockCount(song.duration_ms);
  const liveCollected = isCurrent ? statusData?.current?.waveform_blocks_collected : null;
  const presentBlocks = liveCollected != null ? liveCollected : countPresentBlocks(wf?.values ?? null);
  const coverage = coveragePercent(presentBlocks, expectedBlocks);
  const coverageDone = coverage >= 100 || wfComplete; // 100% or completed -> check mark, emerald, no pulse
  // D-575: pulse only while the current song records in an active mode and is not complete
  const recordMode = isCurrent ? statusData?.current?.waveform_record_mode ?? null : null;
  const coveragePulsing = !coverageDone && (recordMode === "initial" || recordMode === "partial_refetch" || recordMode === "full_revalidation");
  // D-549: energy score - live value of the current song, else the energies map (daemon mode only)
  const wfEnergy =
    waveformMode === "daemon"
      ? isCurrent
        ? (statusData?.current?.waveform_energy ?? null)
        : (waveforms.data?.energies?.[song.spotify_track_id ?? ""] ?? null)
      : null;
  // D-565: percent comes from the shared usePlayhead hook (playheadPercent, clamped 0..100)
  const playheadPct = isCurrent && song.duration_ms > 0 ? playheadPercentValue : null;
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
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      data-testid="song-detail-dialog"
      onClick={onClose}
    >
      {/* D-494: dialog width = page content width (max-w-5xl), responsive with margin */}
      <Card className="w-full max-w-5xl space-y-1 text-sm">
        <div onClick={(e) => e.stopPropagation()}>
          {/* D-458: position as "#{position} " prefix directly before the title */}
          <h2 className="mb-2 text-lg font-semibold" data-testid="song-detail-title">#{song.position} {song.title}</h2>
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
          {waveformMode !== "off" && wf?.values && (
            <div className="relative mb-4 h-16 w-full overflow-hidden rounded" data-testid="song-detail-waveform">
              {/* D-541: bars + badge row via the shared WaveformDisplay helper (same testids) */}
              <WaveformDisplay
                values={wf.values}
                testId="song-detail-waveform-bars"
                totalBlocks={wf.totalBlocks}
                live={isCurrent && statusData?.current?.waveform_recording_status === "growing"}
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
              />
              {/* D-575: coverage circle, bottom right of the waveform area, desktop only
                  (hidden md:flex); the number is the coverage in % (0..99), at 100% (or a
                  completed recording) a check mark instead - never a "%" sign; while the
                  current song records (initial/partial_refetch/full_revalidation) a red
                  shadow pulses from the circle edge, at 100%/completed the circle is emerald
                  without a shadow. Replaces the former complete badge (D-536). */}
              <span
                data-testid="song-detail-waveform-coverage"
                title="Coverage"
                className={`absolute bottom-1 right-1 z-10 hidden h-6 w-6 items-center justify-center rounded-full text-[10px] font-semibold md:flex ${
                  coverageDone ? "bg-emerald-600 text-emerald-50" : "bg-neutral-800/80 text-neutral-200"
                } ${coveragePulsing ? "coverage-pulse" : ""}`}
              >
                {coverageDone ? "✓" : coverage}
              </span>
              {playheadPct !== null && <Playhead variant="line" percent={playheadPct} testId="song-detail-playhead" />}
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
          <div className="pt-2">
            <Button variant="ghost" onClick={onClose} testId="song-detail-close">
              Schließen
            </Button>
          </div>
        </div>
      </Card>
    </div>
  );
}
