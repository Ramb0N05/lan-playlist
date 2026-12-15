import { useEffect, useState } from "react";
import { useQuery, type UseQueryOptions } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";

// NFR-004: live data via polling, default 10 s
export const POLL_INTERVAL_MS = 10_000;
// public status poll: 2 s (progress itself ticks locally every second, D-483, aendert D-482)
export const STATUS_POLL_INTERVAL_MS = 2_000;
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
}

// displayed position = server position + elapsed time since the client received
// the response (client receive time avoids clock skew); frozen while paused,
// clamped to the song duration
export function computeDisplayedMs(current: ProgressSource, receivedAt: number, now: number): number {
  const base = current.position_ms ?? current.progress_ms ?? 0;
  let value = current.is_playing ? base + (now - receivedAt) : base;
  if (current.duration_ms > 0) value = Math.min(value, current.duration_ms);
  return Math.max(0, value);
}

// MOD-354: generalized hook - works for the public status current block and for
// the monitoring current_track block alike
export function useTrackProgress(track: ProgressSource | null | undefined): number {
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const [displayedMs, setDisplayedMs] = useState(0);

  useEffect(() => {
    if (track) setReceivedAt(Date.now());
  }, [track]);

  useEffect(() => {
    if (!track) {
      setDisplayedMs(0);
      return;
    }
    const tick = () => setDisplayedMs(computeDisplayedMs(track, receivedAt ?? Date.now(), Date.now()));
    tick();
    const id = setInterval(tick, PROGRESS_TICK_MS);
    return () => clearInterval(id);
  }, [track, receivedAt]);

  return displayedMs;
}

export function usePlaybackProgress(status: PublicStatus | undefined): number {
  return useTrackProgress(status?.current ?? null);
}

// block 8: frame-accurate local progress via requestAnimationFrame - the fill advances
// continuously (start value + elapsed time), so status polls only correct the base and
// the movement is linear and independent of the poll tick (no breathing/ticking)
export function useSmoothProgress(track: ProgressSource | null | undefined): number {
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const [displayedMs, setDisplayedMs] = useState(0);

  useEffect(() => {
    if (track) setReceivedAt(Date.now());
  }, [track]);

  useEffect(() => {
    if (!track) {
      setDisplayedMs(0);
      return;
    }
    let raf = 0;
    const tick = () => {
      setDisplayedMs(computeDisplayedMs(track, receivedAt ?? Date.now(), Date.now()));
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [track, receivedAt]);

  return displayedMs;
}
