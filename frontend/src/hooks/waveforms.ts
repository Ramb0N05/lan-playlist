// D-453: batched waveform fetch - one request for all track ids of the visible cards,
// long staleTime (waveforms are effectively immutable per track).
// D-470: in mode "off" no waveform fetch happens at all.
// D-484: daemon-mode values are [l, r] stereo pairs on a 100 ms grid (api mode keeps
// its 300 plain 0..255 buckets). D-485: display merges the 100 ms blocks into
// WAVEFORM_DISPLAY_BUCKET_MS display buckets (max of the blocks per channel).
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PublicStatus } from "../api/types";

const WAVEFORM_STALE_TIME_MS = 30 * 60_000;

// D-485: the 100 ms capture blocks are merged into 500 ms display buckets
export const WAVEFORM_DISPLAY_BUCKET_MS = 500;
// capture grid of the daemon recording (D-484)
export const WAVEFORM_BLOCK_MS = 100;
// D-491: short songs show the raw 100 ms blocks as display buckets (no 500 ms merge)
export const WAVEFORM_SHORT_SONG_MS = 150_000;
// D-493: while the current song records, waveform queries are refreshed at most this often
export const WAVEFORM_GROW_REFETCH_MIN_MS = 5_000;

export type WavePair = [number, number];
// api mode: plain 0..255 bucket; daemon mode: [l, r] RMS pair 0..1; null = gap (D-481)
type RawWaveValue = number | WavePair | null;

export function useWaveforms(ids: (string | null | undefined)[], enabled = true) {
  const unique = Array.from(new Set(ids.filter((x): x is string => !!x))).sort();
  return useQuery<{ waveforms: Record<string, RawWaveValue[]>; bpms: Record<string, number | null> }>({
    queryKey: ["waveforms", ...unique],
    queryFn: async () => {
      const res = await api.get<{ waveforms: Record<string, RawWaveValue[]>; bpms?: Record<string, number | null> }>(`/api/public/waveforms?ids=${unique.map(encodeURIComponent).join(",")}`);
      return { waveforms: res.waveforms ?? {}, bpms: res.bpms ?? {} }; // D-499: bpms map (daemon mode)
    },
    staleTime: WAVEFORM_STALE_TIME_MS,
    enabled: enabled && unique.length > 0,
  });
}

function normalizeChannel(values: (number | null)[]): (number | null)[] {
  // D-473: scale raw values against the channel maximum to 0..255 so the wave does not
  // jump while it grows (api-mode buckets are already 0..255). D-481: null stays null.
  const max = values.reduce<number>((m, v) => Math.max(m, v ?? 0), 0);
  if (max <= 0) return values.map((v) => (v === null ? null : 0));
  return values.map((v) => (v === null ? null : Math.round((v / max) * 255)));
}

// D-484/D-485/D-491: normalize per channel to 0..255 over the ENTIRE present value
// list (old + newly added values together) and upmix api-mode mono buckets to [v, v].
// The scaling is deterministic: if the channel maximum is unchanged, no displayed bar
// value changes (no re-scaling jump when missing values are added later). null gaps
// (D-481) stay null.
export function normalizeWaveValues(values: RawWaveValue[]): (WavePair | null)[] {
  const l = normalizeChannel(values.map((v) => (Array.isArray(v) ? v[0] : v)));
  const r = normalizeChannel(values.map((v) => (Array.isArray(v) ? v[1] : v)));
  return values.map((_, i) => (l[i] === null ? null : [l[i] as number, r[i] as number]));
}

// D-485: merge the source blocks into display buckets - per channel the maximum of
// the blocks in the bucket; a bucket with only null entries stays a gap (D-481)
export function bucketWaveValues(values: (WavePair | null)[], sourceMs: number, bucketMs: number = WAVEFORM_DISPLAY_BUCKET_MS): (WavePair | null)[] {
  if (!values.length || bucketMs <= sourceMs) return values;
  const per = Math.max(1, Math.round(bucketMs / sourceMs));
  const out: (WavePair | null)[] = [];
  for (let b = 0; b * per < values.length; b++) {
    const slice = values.slice(b * per, (b + 1) * per);
    const present = slice.filter((v): v is WavePair => v !== null);
    if (!present.length) {
      out.push(null);
      continue;
    }
    out.push([Math.max(...present.map((p) => p[0])), Math.max(...present.map((p) => p[1]))]);
  }
  return out;
}

export interface CardWaveform {
  values: (WavePair | null)[] | null; // sparse display buckets; null = no data (renders nothing, D-485)
  viewBoxWidth: number; // ceil(durationMs / 500) daemon display buckets, 300 for api buckets
}

// D-470/D-473/D-485: pick the waveform of one song card per the configured source mode
// (disjunct decision tree). Returns null in mode "off" (nothing is rendered at all).
export function cardWaveform(
  mode: "off" | "api" | "daemon" | undefined,
  trackId: string,
  durationMs: number,
  waveforms: Record<string, RawWaveValue[]> | undefined,
  current: PublicStatus["current"],
): CardWaveform | null {
  if (mode === "off") return null;
  if (mode === "daemon") {
    // D-485/D-491: display bucket size - short songs (< 150 s) show the raw 100 ms
    // blocks as buckets, longer songs merge into 500 ms buckets; api mode stays at 300
    const bucketMs = durationMs < WAVEFORM_SHORT_SONG_MS ? WAVEFORM_BLOCK_MS : WAVEFORM_DISPLAY_BUCKET_MS;
    const viewBoxWidth = Math.max(1, Math.ceil(durationMs / bucketMs));
    // growing: only the confirmed 100 ms blocks of the current song, live from the status poll
    const live = current && current.spotify_track_id === trackId ? current.waveform_live : undefined;
    if (live && Object.keys(live).length > 0) {
      const idxs = Object.keys(live).map(Number).sort((a, b) => a - b);
      const sparse: RawWaveValue[] = new Array(idxs[idxs.length - 1] + 1).fill(null);
      for (const k of idxs) sparse[k] = live[String(k)];
      return { values: bucketWaveValues(normalizeWaveValues(sparse), WAVEFORM_BLOCK_MS, bucketMs), viewBoxWidth };
    }
    // complete/partial recordings come via the batched waveforms endpoint (100 ms stereo blocks)
    const rec = waveforms?.[trackId];
    if (rec && rec.length) return { values: bucketWaveValues(normalizeWaveValues(rec), WAVEFORM_BLOCK_MS, bucketMs), viewBoxWidth };
    return { values: null, viewBoxWidth };
  }
  // api mode: unchanged D-453 path (300 buckets 0..255, upmixed to both halves, no bucketing)
  const api = waveforms?.[trackId] ?? null;
  return { values: api ? normalizeWaveValues(api) : null, viewBoxWidth: 300 };
}
