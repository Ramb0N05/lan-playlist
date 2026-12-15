// D-453: batched waveform fetch - one request for all track ids of the visible cards,
// long staleTime (waveforms are effectively immutable per track).
// D-470: in mode "off" no waveform fetch happens at all.
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";

const WAVEFORM_STALE_TIME_MS = 30 * 60_000;

export function useWaveforms(ids: (string | null | undefined)[], enabled = true) {
  const unique = Array.from(new Set(ids.filter((x): x is string => !!x))).sort();
  return useQuery<Record<string, (number | null)[]>>({
    queryKey: ["waveforms", ...unique],
    queryFn: async () => {
      const res = await api.get<{ waveforms: Record<string, (number | null)[]> }>(`/api/public/waveforms?ids=${unique.map(encodeURIComponent).join(",")}`);
      return res.waveforms ?? {};
    },
    staleTime: WAVEFORM_STALE_TIME_MS,
    enabled: enabled && unique.length > 0,
  });
}

// D-473: scale raw daemon values (RMS 0..1) against the current maximum to 0..255,
// so the wave does not jump while it grows (api-mode buckets are already 0..255).
// D-481: null entries (seconds before a partial recording started) stay null and
// render as gaps - the wave keeps its original offset instead of sliding to bar 0
export function normalizeWaveValues(values: (number | null)[]): (number | null)[] {
  const max = values.reduce<number>((m, v) => Math.max(m, v ?? 0), 0);
  if (max <= 0) return values.map((v) => (v === null ? null : 0));
  return values.map((v) => (v === null ? null : Math.round((v / max) * 255)));
}

export interface CardWaveform {
  values: (number | null)[] | null; // sparse: array index = second (daemon) or bucket (api)
  viewBoxWidth: number; // 300 for api buckets, song duration in seconds for daemon
}

// D-470/D-473: pick the waveform of one song card per the configured source mode
// (disjunct decision tree). Returns null in mode "off" (nothing is rendered at all).
export function cardWaveform(
  mode: "off" | "api" | "daemon" | undefined,
  trackId: string,
  durationMs: number,
  waveforms: Record<string, (number | null)[]> | undefined,
  current: PublicStatus["current"],
): CardWaveform | null {
  if (mode === "off") return null;
  const durationS = Math.max(1, Math.round(durationMs / 1000));
  if (mode === "daemon") {
    // growing: only the confirmed seconds of the current song, live from the status poll
    const live = current && current.spotify_track_id === trackId ? current.waveform_live : undefined;
    if (live && Object.keys(live).length > 0) {
      const idxs = Object.keys(live).map(Number).sort((a, b) => a - b);
      const sparse: (number | null)[] = new Array(idxs[idxs.length - 1] + 1).fill(null);
      for (const k of idxs) {
        const v = live[String(k)];
        // D-484: live values are [l, r] pairs; D-485 reworks the stereo rendering - until
        // then the louder channel stands in for the bar
        sparse[k] = Array.isArray(v) ? Math.max(v[0], v[1]) : v;
      }
      const present = sparse.filter((v): v is number => v !== null);
      const max = Math.max(...present);
      const scaled = sparse.map((v) => (v === null ? null : max <= 0 ? 0 : Math.round((v / max) * 255)));
      return { values: scaled, viewBoxWidth: durationS };
    }
    // complete/partial recordings come via the batched waveforms endpoint (per-second values)
    const rec = waveforms?.[trackId];
    if (rec && rec.length) return { values: normalizeWaveValues(rec), viewBoxWidth: durationS };
    return { values: null, viewBoxWidth: durationS };
  }
  // api mode: unchanged D-453 path (300 buckets 0..255)
  return { values: waveforms?.[trackId] ?? null, viewBoxWidth: 300 };
}
