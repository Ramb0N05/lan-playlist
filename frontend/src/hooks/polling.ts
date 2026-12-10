import { useQuery, type UseQueryOptions } from "@tanstack/react-query";
import { api } from "../api/client";

// NFR-004: live data via polling, default 10 s
export const POLL_INTERVAL_MS = 10_000;

export function usePollingQuery<T>(key: string[], path: string, options?: Partial<UseQueryOptions<T>>) {
  return useQuery<T>({
    queryKey: key,
    queryFn: () => api.get<T>(path),
    refetchInterval: POLL_INTERVAL_MS,
    ...options,
  });
}
