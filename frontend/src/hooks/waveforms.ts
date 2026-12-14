// D-453: batched waveform fetch - one request for all track ids of the visible cards,
// long staleTime (waveforms are effectively immutable per track).
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";

const WAVEFORM_STALE_TIME_MS = 30 * 60_000;

export function useWaveforms(ids: (string | null | undefined)[]) {
  const unique = Array.from(new Set(ids.filter((x): x is string => !!x))).sort();
  return useQuery<Record<string, number[]>>({
    queryKey: ["waveforms", ...unique],
    queryFn: async () => {
      const res = await api.get<{ waveforms: Record<string, number[]> }>(`/api/public/waveforms?ids=${unique.map(encodeURIComponent).join(",")}`);
      return res.waveforms ?? {};
    },
    staleTime: WAVEFORM_STALE_TIME_MS,
    enabled: unique.length > 0,
  });
}
