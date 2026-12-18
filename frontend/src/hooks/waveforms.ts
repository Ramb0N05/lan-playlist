// D-453: batched waveform fetch - one request for all track ids of the visible cards,
// long staleTime (waveforms are effectively immutable per track).
// D-470: in mode "off" no waveform fetch happens at all.
// D-484: daemon-mode values are [l, r] stereo pairs on a 100 ms grid (api mode keeps
// its 300 plain 0..255 buckets). D-504: the raw 100 ms blocks are always displayed
// as-is - no 500 ms merge, no short-song gate (D-485/D-491/D-496 display merge removed).
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Tonality } from "../lib/tonality";
import type { PublicStatus } from "../api/types";

const WAVEFORM_STALE_TIME_MS = 30 * 60_000;

// capture grid of the daemon recording (D-484) - also the display grid (D-504)
export const WAVEFORM_BLOCK_MS = 100;
// D-493: while the current song records, waveform queries are refreshed at most this often
export const WAVEFORM_GROW_REFETCH_MIN_MS = 5_000;

export type WavePair = [number, number];
// api mode: plain 0..255 bucket; daemon mode: [l, r] RMS pair 0..1; null = gap (D-481)
type RawWaveValue = number | WavePair | null;

export function useWaveforms(ids: (string | null | undefined)[], enabled = true) {
  const unique = Array.from(new Set(ids.filter((x): x is string => !!x))).sort();
  return useQuery<{ waveforms: Record<string, RawWaveValue[]>; bpms: Record<string, number | null>; keys: Record<string, Tonality | null>; completes: Record<string, boolean>; energies: Record<string, number | null>; flags: Record<string, Record<string, string[]> | null> }>({
    queryKey: ["waveforms", ...unique],
    queryFn: async () => {
      const res = await api.get<{ waveforms: Record<string, RawWaveValue[]>; bpms?: Record<string, number | null>; keys?: Record<string, Tonality | null>; complete?: Record<string, boolean>; energies?: Record<string, number | null>; flags?: Record<string, Record<string, string[]> | null> }>(`/api/public/waveforms?ids=${unique.map(encodeURIComponent).join(",")}`);
      // D-499: bpms map (daemon mode); D-515: keys map ({key, mode} per track, daemon mode); D-536: completes map (daemon mode only); D-549: energies map (daemon mode only); D-572: flags map (per-block feature flags per track, null = no flag data, daemon mode only)
      return { waveforms: res.waveforms ?? {}, bpms: res.bpms ?? {}, keys: res.keys ?? {}, completes: res.complete ?? {}, energies: res.energies ?? {}, flags: res.flags ?? {} };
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

// D-484/D-491/D-504: normalize per channel to 0..255 over the ENTIRE present value
// list (old + newly added values together) and upmix api-mode mono buckets to [v, v].
// The scaling is deterministic: if the channel maximum is unchanged, no displayed bar
// value changes (no re-scaling jump when missing values are added later). null gaps
// (D-481) stay null.
export function normalizeWaveValues(values: RawWaveValue[]): (WavePair | null)[] {
  const l = normalizeChannel(values.map((v) => (Array.isArray(v) ? v[0] : v)));
  const r = normalizeChannel(values.map((v) => (Array.isArray(v) ? v[1] : v)));
  return values.map((_, i) => (l[i] === null ? null : [l[i] as number, r[i] as number]));
}

// Live recording growth uses ABSOLUTE scaling (raw loopback RMS 0..1 clamped -> 0..255)
// instead of the per-poll max normalization: appending new blocks then never rescales
// existing bars, so an unchanged block keeps an identical rendered value and never
// re-animates - only genuinely new or corrected blocks change (and re-animate via
// the per-bar key in WaveformDisplay). Without this, every new channel maximum during
// recording rescaled the whole wave and the full length re-animated on every poll.
// Stored/complete waves keep the max normalization of D-473.
export function normalizeWaveValuesLive(values: RawWaveValue[]): (WavePair | null)[] {
  const to255 = (v: number | null): number => Math.round(Math.max(0, Math.min(1, v ?? 0)) * 255);
  return values.map((v) => {
    if (v === null) return null;
    const l = Array.isArray(v) ? v[0] : v;
    const r = Array.isArray(v) ? v[1] : v;
    return [to255(l), to255(r)];
  });
}

export interface CardWaveform {
  values: (WavePair | null)[] | null; // sparse 100 ms blocks (daemon) / 300 api buckets; null = no data (renders nothing, D-485)
  totalBlocks?: number; // D-533: total grid size ceil(durationMs/100) in daemon mode (fixed bar positions); undefined in api mode (grid = 300 buckets)
  flags?: Record<string, string[]> | null; // D-572: per-block feature flags (daemon mode; live override for the current song, else the waveforms endpoint's flags map; null = no flag data)
}

// D-470/D-473/D-504: pick the waveform of one song card per the configured source mode
// (disjunct decision tree). Returns null in mode "off" (nothing is rendered at all).
// Daemon mode always renders the raw 100 ms blocks (D-504 - no 500 ms merge, no
// short-song gate); api mode stays at its 300 buckets.
export function cardWaveform(
  mode: "off" | "api" | "daemon" | undefined,
  trackId: string,
  durationMs: number,
  waveforms: Record<string, RawWaveValue[]> | undefined,
  current: PublicStatus["current"],
  flagsMap?: Record<string, Record<string, string[]> | null>,
): CardWaveform | null {
  if (mode === "off") return null;
  if (mode === "daemon") {
    // D-533: the total grid comes from the song length - every block index keeps its fixed
    // position [i, totalBlocks) at a constant card width; a partial recording fills
    // exactly the time-proportional part of the card, from the left
    const totalBlocks = Math.max(1, Math.ceil((durationMs || 0) / WAVEFORM_BLOCK_MS));
    // live override for the current song: only the confirmed 100 ms blocks, live from the
    // status poll / SSE blocks deltas
    const isCurrent = !!current && current.spotify_track_id === trackId;
    const live = isCurrent ? current.waveform_live : undefined;
    // D-572: live feature flags of the current song override the stored flags map while recording
    const liveFlags = isCurrent ? (current.waveform_flags ?? null) : null;
    // D-522: while a recording of the current song is ACTIVE (status "growing"), the live
    // override wins even when still empty - a fresh recording of an invalidated song must
    // not fall back to the stored old wave (the backend drops it at recording start)
    const recordingActive = isCurrent && (current.waveform_recording_status === "growing" || (live != null && Object.keys(live).length > 0));
    if (recordingActive) {
      const keys = Object.keys(live ?? {});
      const flags = liveFlags ?? flagsMap?.[trackId] ?? null;
      if (keys.length === 0) return { values: null, totalBlocks, flags };
      const idxs = keys.map(Number).sort((a, b) => a - b);
      const sparse: RawWaveValue[] = new Array(idxs[idxs.length - 1] + 1).fill(null);
      for (const k of idxs) sparse[k] = (live as Record<string, RawWaveValue>)[String(k)];
      return { values: normalizeWaveValuesLive(sparse), totalBlocks, flags };
    }
    // complete/partial recordings come via the batched waveforms endpoint (100 ms stereo blocks)
    const rec = waveforms?.[trackId];
    const flags = flagsMap?.[trackId] ?? null;
    if (rec && rec.length) return { values: normalizeWaveValues(rec), totalBlocks, flags };
    return { values: null, totalBlocks, flags };
  }
  // api mode: unchanged D-453 path (300 buckets 0..255, upmixed to both halves, no bucketing)
  const api = waveforms?.[trackId] ?? null;
  return { values: api ? normalizeWaveValues(api) : null };
}
