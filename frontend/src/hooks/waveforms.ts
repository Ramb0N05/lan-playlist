// D-453: batched waveform fetch - long staleTime (waveforms are effectively immutable
// per track). D-470: in mode "off" no waveform fetch happens at all.
// W1: in daemon mode the endpoint's raw 100 ms [l, r] blocks are several MB for many
// queue songs in one response, so the ids load in batches of WAVEFORM_BATCH_SIZE with
// at most WAVEFORM_MAX_PARALLEL requests in flight (current song first), one query per
// batch under the shared ["waveforms", ...batchIds] cache prefix. Api mode (300 small
// buckets per track) still loads all ids in one request.
// D-484: daemon-mode values are [l, r] stereo pairs on a 100 ms grid (api mode keeps
// its 300 plain 0..255 buckets). D-504: the raw 100 ms blocks are always displayed
// as-is - no 500 ms merge, no short-song gate (D-485/D-491/D-496 display merge removed).
import { useMemo, useRef, useSyncExternalStore } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Tonality } from "../lib/tonality";
import type { PublicStatus } from "../api/types";
import { normalizeWaveValues, type RawWaveValue, type WavePair } from "../lib/waveformNormalize";
import { computeBatchEnablement, planWaveformBatches, WAVEFORM_MAX_PARALLEL } from "../lib/waveformBatchQueue";
import { isRecordingActive } from "../lib/waveformLive";

export { normalizeWaveValues };
export type { RawWaveValue, WavePair };

const WAVEFORM_STALE_TIME_MS = 30 * 60_000;

// capture grid of the daemon recording (D-484) - also the display grid (D-504)
export const WAVEFORM_BLOCK_MS = 100;
// D-493: while the current song records, waveform queries are refreshed at most this often
export const WAVEFORM_GROW_REFETCH_MIN_MS = 5_000;

export interface WaveformBatchData {
  waveforms: Record<string, RawWaveValue[]>;
  bpms: Record<string, number | null>; // D-499
  keys: Record<string, Tonality | null>; // D-515
  completes: Record<string, boolean>; // D-536 (daemon mode only)
  invalidated: Record<string, boolean>; // D-623: re-record pending (daemon mode only)
  energies: Record<string, number | null>; // D-549 (daemon mode only)
  flags: Record<string, Record<string, string[]> | null>; // D-572 (daemon mode only)
}

const EMPTY_BATCH_DATA: WaveformBatchData = { waveforms: {}, bpms: {}, keys: {}, completes: {}, invalidated: {}, energies: {}, flags: {} };

async function fetchWaveformBatch(batch: string[]): Promise<WaveformBatchData> {
  const res = await api.get<{ waveforms: Record<string, RawWaveValue[]>; bpms?: Record<string, number | null>; keys?: Record<string, Tonality | null>; complete?: Record<string, boolean>; invalidated?: Record<string, boolean>; energies?: Record<string, number | null>; flags?: Record<string, Record<string, string[]> | null> }>(`/api/public/waveforms?ids=${batch.map(encodeURIComponent).join(",")}`);
  // D-499: bpms map (daemon mode); D-515: keys map ({key, mode} per track, daemon mode); D-536: completes map (daemon mode only); D-549: energies map (daemon mode only); D-572: flags map (per-block feature flags per track, null = no flag data, daemon mode only)
  return { waveforms: res.waveforms ?? {}, bpms: res.bpms ?? {}, keys: res.keys ?? {}, completes: res.complete ?? {}, invalidated: res.invalidated ?? {}, energies: res.energies ?? {}, flags: res.flags ?? {} };
}

function mergeBatchData(into: WaveformBatchData, part: WaveformBatchData): void {
  Object.assign(into.waveforms, part.waveforms);
  Object.assign(into.bpms, part.bpms);
  Object.assign(into.keys, part.keys);
  Object.assign(into.completes, part.completes);
  Object.assign(into.invalidated, part.invalidated);
  Object.assign(into.energies, part.energies);
  Object.assign(into.flags, part.flags);
}

export interface UseWaveformsResult {
  data: WaveformBatchData | undefined;
  // W1: ids whose batch is still being fetched (per-card loading placeholder);
  // a failed batch is NOT listed here (its cards show "keine Waveform" instead)
  loadingIds: string[];
}

export interface WaveformCacheSlice {
  found: boolean; // some cached ["waveforms", ...] batch contains the track
  loading: boolean; // that batch is still pending
  data: WaveformBatchData | undefined; // merged data of all cached batches containing the track
}

// R2: reactive read-only view of the SHARED waveform batch cache (the same
// ["waveforms", ...batch] queryKeys the queue cards populate) - the song detail dialog
// reads the track's slice from here instead of firing its own single-id useWaveforms
// query, which would fetch the same track a second time under a different batch key
export function useWaveformCacheSlice(trackId: string | null | undefined): WaveformCacheSlice {
  const queryClient = useQueryClient();
  const ref = useRef<{ sig: string; value: WaveformCacheSlice } | null>(null);
  return useSyncExternalStore(
    (onChange) => queryClient.getQueryCache().subscribe(onChange),
    () => {
      const cache = queryClient.getQueryCache();
      let sig = "";
      const merged: WaveformBatchData = { waveforms: {}, bpms: {}, keys: {}, completes: {}, invalidated: {}, energies: {}, flags: {} };
      let found = false;
      let loading = false;
      for (const q of cache.findAll({ queryKey: ["waveforms"] })) {
        const ids = q.queryKey.slice(1) as string[];
        sig += `${ids.join("+")}:${q.state.status}:${q.state.dataUpdatedAt};`;
        if (trackId && ids.includes(trackId)) {
          found = true;
          if (q.state.status === "pending") loading = true;
          const d = q.state.data as WaveformBatchData | undefined;
          if (d) mergeBatchData(merged, d);
        }
      }
      const value: WaveformCacheSlice = { found, loading, data: found ? merged : undefined };
      if (ref.current && ref.current.sig === sig) return ref.current.value;
      ref.current = { sig, value };
      return value;
    },
  );
}

export function useWaveforms(
  ids: (string | null | undefined)[],
  enabled = true,
  mode: "off" | "api" | "daemon" = "daemon",
  currentId?: string | null,
): UseWaveformsResult {
  const queryClient = useQueryClient();
  // api mode keeps the single sorted all-ids request (unchanged D-453 key)
  const unique = useMemo(() => Array.from(new Set(ids.filter((x): x is string => !!x))).sort(), [ids.join("\u0001")]);
  const apiEnabled = enabled && mode === "api" && unique.length > 0;
  const single = useQuery<WaveformBatchData>({
    queryKey: ["waveforms", ...unique],
    queryFn: () => fetchWaveformBatch(unique),
    staleTime: WAVEFORM_STALE_TIME_MS,
    enabled: apiEnabled,
  });
  // W1 daemon mode: batches of WAVEFORM_BATCH_SIZE, current song first, max
  // WAVEFORM_MAX_PARALLEL in flight (FIFO via computeBatchEnablement over the cache)
  const idsKey = ids.join("\u0001");
  const batches = useMemo(
    () => (mode === "daemon" ? planWaveformBatches(ids, currentId) : []),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- idsKey stands in for the ids array identity
    [mode, idsKey, currentId],
  );
  const daemonEnabled = enabled && mode === "daemon";
  const enablement = computeBatchEnablement(
    batches.map((batch) => {
      const state = queryClient.getQueryState<WaveformBatchData>(["waveforms", ...batch]);
      const fresh = !!state && state.status === "success" && !state.isInvalidated && Date.now() - state.dataUpdatedAt < WAVEFORM_STALE_TIME_MS;
      return { fresh };
    }),
    WAVEFORM_MAX_PARALLEL,
  );
  const batchQueries = useQueries({
    queries: batches.map((batch, i) => ({
      queryKey: ["waveforms", ...batch],
      queryFn: () => fetchWaveformBatch(batch),
      staleTime: WAVEFORM_STALE_TIME_MS,
      enabled: daemonEnabled && enablement[i],
    })),
  });
  const data = useMemo<WaveformBatchData | undefined>(() => {
    if (mode !== "daemon") return single.data;
    const merged: WaveformBatchData = { waveforms: {}, bpms: {}, keys: {}, completes: {}, invalidated: {}, energies: {}, flags: {} };
    for (const q of batchQueries) if (q.data) mergeBatchData(merged, q.data);
    return merged;
  }, [mode, single.data, batchQueries]);
  const loadingIds = useMemo(() => {
    if (mode !== "daemon") return single.isPending && apiEnabled ? unique : [];
    const out: string[] = [];
    batches.forEach((batch, i) => {
      const q = batchQueries[i];
      if (daemonEnabled && q && q.isPending) out.push(...batch);
    });
    return out;
  }, [mode, single.isPending, apiEnabled, unique, batches, batchQueries, daemonEnabled]);
  return { data, loadingIds };
}

// B1: live recording values use the SAME max normalization as stored waves
// (normalizeWaveValues over all live values) - pure display scaling; the raw RMS
// values persisted in waveform_recording stay unchanged (0..1 in the DB).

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
  invalidatedMap?: Record<string, boolean>, // D-623/D-634: re-record pending per track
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
    // D-522/D-629: while a recording of the current song is ACTIVE (record mode reported,
    // regardless of the row status growing/partial/null), the live override wins even when
    // still empty - a fresh recording of an invalidated song must not fall back to the
    // stored old wave (the backend drops it at recording start); with no live blocks yet
    // and no stored wave the card renders the placeholder (values null + live)
    const recordingActive = isCurrent && (isRecordingActive(current) || (live != null && Object.keys(live).length > 0));
    if (recordingActive) {
      const keys = Object.keys(live ?? {});
      const flags = liveFlags ?? flagsMap?.[trackId] ?? null;
      if (keys.length === 0) {
        // B2: no confirmed blocks yet - fall back to the stored recording when
        // present; never render a hard empty wave while a recording is active.
        // D-634: the fallback is skipped when the row is INVALIDATED (re-record pending)
        // - the stored wave is the old, invalidated one and must not be shown while the
        // new recording is starting; the placeholder (values null) renders instead
        const rec0 = waveforms?.[trackId];
        if (rec0 && rec0.length && !invalidatedMap?.[trackId]) return { values: normalizeWaveValues(rec0), totalBlocks, flags };
        return { values: null, totalBlocks, flags };
      }
      const idxs = keys.map(Number).sort((a, b) => a - b);
      const sparse: RawWaveValue[] = new Array(idxs[idxs.length - 1] + 1).fill(null);
      for (const k of idxs) sparse[k] = (live as Record<string, RawWaveValue>)[String(k)];
      // B1: live values are display-scaled with the max normalization (normalizeWaveValues);
      // the persisted raw values stay untouched
      return { values: normalizeWaveValues(sparse), totalBlocks, flags };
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
