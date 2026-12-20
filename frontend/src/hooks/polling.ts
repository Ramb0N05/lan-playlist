import { useEffect, useRef, useState } from "react";
import { useQuery, type UseQueryOptions } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";
import { WAVEFORM_BLOCK_MS } from "./waveforms";
import { sseFallbackActive } from "./liveStream";
import { SEEK_JUMP_MS, SMOOTH_WINDOW_MS, smoothStepMs, clampDisplayedMs } from "../lib/progress";
import { nextQueueSongId } from "../lib/playhead";
import { statusPollIntervalMs } from "../lib/statusPoll";

export { SEEK_JUMP_MS, SMOOTH_WINDOW_MS, smoothStepMs, clampDisplayedMs };

// NFR-004: live data via polling, default 10 s
export const POLL_INTERVAL_MS = 10_000;
// public status poll: 2 s (progress itself ticks locally every second, D-483, aendert D-482)
export const STATUS_POLL_INTERVAL_MS = 2_000;
// D-492: adaptive public status poll on Public Home / Meine Übersicht - 1 s while the
// daemon recording is needed (waveform_recording_needed in the last status response),
// otherwise 5 s; the nav query in App.tsx stays fixed at NAV_STATUS_POLL_MS
export const STATUS_POLL_RECORDING_MS = 1_000;
export const STATUS_POLL_IDLE_MS = 5_000;
export const NAV_STATUS_POLL_MS = 5_000;

export function statusRefetchInterval(query: { state: { data?: PublicStatus | null } }): number {
  // D-506: in daemon mode the live data (position, waveform blocks) arrives via the
  // SSE stream, so the status poll stays at STATUS_POLL_IDLE_MS; only when the stream
  // failed (fallback flag) does the D-492 1 s path apply again while recording is needed.
  // B3: in the last 3 s of the current song the poll drops to 1 s (lib/statusPoll.ts)
  const data = query.state.data;
  const needed = data?.waveform_recording_needed === true;
  const sseLive = data?.waveform_source === "daemon" && !sseFallbackActive();
  return statusPollIntervalMs(data?.current ?? null, needed, sseLive);
}
// local progress ticker: no network request
export const PROGRESS_TICK_MS = 1_000;

export function usePollingQuery<T>(key: string[], path: string, options?: Partial<UseQueryOptions<T>>) {
  return useQuery<T>({
    queryKey: key,
    queryFn: () => api.get<T>(path),
    refetchInterval: POLL_INTERVAL_MS,
    refetchOnWindowFocus: false,
    ...options,
  });
}

export interface ProgressSource {
  position_ms: number | null;
  progress_ms?: number;
  is_playing: boolean;
  duration_ms: number;
  waveform_blocks_collected?: number | null; // D-498: daemon mode, confirmed 100 ms blocks of the current song
  latency_ms?: number | null; // D-521: measured transport delay of the last beat (replaces the fixed lead)
}

// D-498/D-503/D-525: lower-bound helper from the newest waveform info - the frontier of
// the CURRENT play (waveform_blocks_collected = highest block index of this play + 1,
// 0 without a recording session) * 100 ms; it restarts with every song because the
// backend reports the new play's frontier, never the stored row length. D-525: it is NOT
// used to clamp the displayed position anymore - the display may lie slightly before the
// last received waveform sample
export function waveformFloorMs(track: ProgressSource | null | undefined): number {
  const blocks = track?.waveform_blocks_collected ?? 0;
  return Math.max(0, blocks) * WAVEFORM_BLOCK_MS;
}

// D-510/D-521: the displayed position leads the server position so the progress between
// SSE events / polls looks continuous; every SSE position event resyncs the base
// (new position_ms + observed_at), so the lead never accumulates. D-521: instead of the
// fixed POSITION_LEAD_MS the MEASURED end-to-end latency is used (EWMA-smoothed, clamped
// to 0..3000 ms); POSITION_LEAD_MS is only the initial value until the first measurement
export const POSITION_LEAD_MS = 500;
export const LATENCY_CLAMP_MIN_MS = 0;
export const LATENCY_CLAMP_MAX_MS = 3_000;
// EWMA weight of a new latency measurement (updated with every SSE beat, so well below
// the 5 s freshness requirement)
const LATENCY_EWMA_ALPHA = 0.3;

let measuredLatencyMs: number | null = null;

export function noteMeasuredLatencyMs(ms: number): void {
  if (!Number.isFinite(ms)) return;
  const clamped = Math.min(LATENCY_CLAMP_MAX_MS, Math.max(LATENCY_CLAMP_MIN_MS, ms));
  measuredLatencyMs = measuredLatencyMs === null ? clamped : measuredLatencyMs + LATENCY_EWMA_ALPHA * (clamped - measuredLatencyMs);
  // test hook (ui_dom_check d521): the currently effective lead
  (window as unknown as { __latencyLeadMs?: number }).__latencyLeadMs = currentPositionLeadMs();
}

export function currentPositionLeadMs(): number {
  return measuredLatencyMs ?? POSITION_LEAD_MS;
}

// displayed position = server position + measured lead + elapsed time since the client
// received the response (client receive time avoids clock skew); frozen while paused,
// clamped to the song duration
export function computeDisplayedMs(current: ProgressSource, receivedAt: number, now: number): number {
  const base = current.position_ms ?? current.progress_ms ?? 0;
  let value = current.is_playing ? base + currentPositionLeadMs() + (now - receivedAt) : base;
  if (current.duration_ms > 0) value = Math.min(value, current.duration_ms);
  return Math.max(0, value);
}

// D-488/D-532: the seek/correction decision tree and the easing live in the pure,
// node-testable module lib/progress.ts (re-exported above) - the display advances
// locally at exactly playback tempo; only the correction error is eased with the
// SMOOTH_WINDOW_MS window; not playing freezes, seek > SEEK_JUMP_MS snaps directly,
// and the value stays monotonic while playing.

// D-488: the receive time of the status data is recorded in the SAME render that
// first sees the new data (a ref updated during render). The old effect-based state
// was set only after the render, so rAF ticks between data update and effect ran
// with the new position_ms but the old receivedAt and ran ahead by up to one poll
// interval. Returns [track, receivedAt] refs to be used by the progress hooks.
function useReceiveTime(track: ProgressSource | null | undefined) {
  const trackRef = useRef<ProgressSource | null | undefined>(undefined);
  const receivedAtRef = useRef(0);
  if (track !== trackRef.current) {
    trackRef.current = track;
    receivedAtRef.current = Date.now();
  }
  return { receivedAtRef, trackRef };
}

// MOD-354: generalized hook - works for the public status current block and for
// the monitoring current_track block alike. D-488: receive time from the render
// phase (useReceiveTime) + smoothed correction via smoothStepMs
export function useTrackProgress(track: ProgressSource | null | undefined): number {
  const { receivedAtRef } = useReceiveTime(track);
  const [displayedMs, setDisplayedMs] = useState(0);
  const displayedRef = useRef(0);

  useEffect(() => {
    if (!track) {
      displayedRef.current = 0;
      setDisplayedMs(0);
      return;
    }
    const tick = () => {
      const now = Date.now();
      const target = computeDisplayedMs(track, receivedAtRef.current, now);
      // D-525: the display is NOT clamped onto the newest waveform block - it may lie
      // slightly before the last received waveform sample (waveformFloorMs stays a pure
      // lower-bound helper, not a display clamp)
      const next = clampDisplayedMs(smoothStepMs(displayedRef.current, target, PROGRESS_TICK_MS, track.is_playing), track.duration_ms);
      displayedRef.current = next;
      setDisplayedMs(next);
    };
    tick();
    const id = setInterval(tick, PROGRESS_TICK_MS);
    return () => clearInterval(id);
  }, [track, receivedAtRef]);

  // D-521: a status poll answer can carry the measured latency too (fallback without SSE)
  useEffect(() => {
    if (typeof track?.latency_ms === "number") noteMeasuredLatencyMs(track.latency_ms);
  }, [track?.latency_ms]);

  return displayedMs;
}

export function usePlaybackProgress(status: PublicStatus | undefined): number {
  return useTrackProgress(status?.current ?? null);
}

// D-585: early song-change detection purely from the existing status data (current + queue,
// no extra API call per poll). While the current song plays, a one-shot status refetch is
// scheduled at the expected song end (based on the server position, re-planned after every
// refetch - same pattern as before, now shared by PublicHome and UserView). When the next
// queue song is already known (cyclic, nextQueueSongId), a second safety-net refetch follows
// shortly after the boundary, so in SSE-fallback mode (5 s idle poll) the playhead still
// snaps to the new song within about a second instead of sticking on the old one for
// several seconds. Combined with the immediate refetch on an SSE identity mismatch
// (hooks/liveStream.ts) the song change is seamless; the SSE mismatch protection itself is
// unchanged (stale events still never patch the old current object).
export const SONG_CHANGE_SAFETY_NET_MS = 1_200;

export function useSongChangePrewarm(status: PublicStatus | undefined, refetch: () => void): void {
  const current = status?.current;
  const queue = status?.queue;
  useEffect(() => {
    if (!current || !current.is_playing || current.duration_ms <= 0) return;
    const serverPos = current.position_ms ?? current.progress_ms ?? 0;
    const remaining = current.duration_ms - serverPos;
    if (remaining <= 0) return;
    const nextId = nextQueueSongId(queue ?? [], current.position);
    const id = setTimeout(() => refetch(), Math.min(remaining, 30_000));
    const safety = nextId
      ? setTimeout(() => refetch(), Math.min(remaining, 30_000) + SONG_CHANGE_SAFETY_NET_MS)
      : null;
    return () => {
      clearTimeout(id);
      if (safety !== null) clearTimeout(safety);
    };
    // deps are the primitive values + the stable refetch fn, NOT the whole query result
  }, [current?.position_ms, current?.progress_ms, current?.is_playing, current?.duration_ms, current?.position, queue, refetch]);
}

// D-521: shared latency note for the rAF-based smooth progress hook as well
function useNoteLatency(track: ProgressSource | null | undefined) {
  useEffect(() => {
    if (typeof track?.latency_ms === "number") noteMeasuredLatencyMs(track.latency_ms);
  }, [track?.latency_ms]);
}

// block 8 + D-488: frame-accurate local progress via requestAnimationFrame - the fill
// advances continuously (start value + elapsed time), so status polls only correct the
// base; the receive time is taken in the render phase (useReceiveTime, never ahead of
// the real progress) and poll corrections are eased via smoothStepMs (no visible jump,
// monotonic while playing, seek > 5 s snaps directly)
export function useSmoothProgress(track: ProgressSource | null | undefined): number {
  const { receivedAtRef } = useReceiveTime(track);
  const [displayedMs, setDisplayedMs] = useState(0);
  const displayedRef = useRef(0);

  useEffect(() => {
    if (!track) {
      displayedRef.current = 0;
      setDisplayedMs(0);
      return;
    }
    let raf = 0;
    let last = performance.now();
    const tick = (now: number) => {
      const dt = now - last;
      last = now;
      // rAF timestamps live on the performance.now() timebase, receivedAt on Date.now() -
      // compute the elapsed base with Date.now(), dt only measures the frame gap
      const target = computeDisplayedMs(track, receivedAtRef.current, Date.now());
      // D-525: no clamp onto the newest waveform block - the display may lie slightly
      // before the last received waveform sample (waveformFloorMs is not applied here)
      const next = clampDisplayedMs(smoothStepMs(displayedRef.current, target, dt, track.is_playing), track.duration_ms);
      displayedRef.current = next;
      setDisplayedMs(next);
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [track, receivedAtRef]);

  useNoteLatency(track); // D-521: poll answers can carry the measured latency too

  return displayedMs;
}
