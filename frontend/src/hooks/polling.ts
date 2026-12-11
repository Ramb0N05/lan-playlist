import { useEffect, useState } from "react";
import { useQuery, type UseQueryOptions } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";

// NFR-004: live data via polling, default 10 s
export const POLL_INTERVAL_MS = 10_000;
// public status poll: 5 s (progress itself ticks locally every second)
export const STATUS_POLL_INTERVAL_MS = 5_000;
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

interface ProgressSource {
  position_ms: number | null;
  progress_ms: number;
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

export function usePlaybackProgress(status: PublicStatus | undefined): number {
  const current = status?.current ?? null;
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const [displayedMs, setDisplayedMs] = useState(0);

  useEffect(() => {
    if (status) setReceivedAt(Date.now());
  }, [status]);

  useEffect(() => {
    if (!current) {
      setDisplayedMs(0);
      return;
    }
    const tick = () => setDisplayedMs(computeDisplayedMs(current, receivedAt ?? Date.now(), Date.now()));
    tick();
    const id = setInterval(tick, PROGRESS_TICK_MS);
    return () => clearInterval(id);
  }, [current, receivedAt]);

  return displayedMs;
}
