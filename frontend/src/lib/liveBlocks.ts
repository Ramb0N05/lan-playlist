// D-636: pure builder for the SSE "blocks" delta patch (used by hooks/liveStream.ts, unit
// checked in plain Node). The backend sends the delta as a list of [block_index, [l, r]]
// pairs plus the per-block feature flags [block_index, [flags]] and the daemon-evaluated
// values (key/mode/bpm/energy). Since backend 0.44.4 the delta also carries the
// "spotify_track_id" it belongs to: a delta whose track does not match the current song
// (e.g. a late delta of the previous song after a track change) must NOT be merged into
// the current live wave - it would corrupt the new song's live recording display. Deltas
// without the field (old backends) keep the previous behavior (always applied).
import type { PublicStatus } from "../api/types";

export interface BlocksDelta {
  samples?: unknown;
  feature_flags?: unknown;
  blocks_collected?: number;
  bpm?: number | null;
  energy?: number | null;
  track_key?: number | null;
  track_mode?: number | null;
  spotify_track_id?: string | null; // D-636: track identity of this delta (absent on old backends)
}

type Current = NonNullable<PublicStatus["current"]>;
export type BlocksPatch = Partial<Current>;

// Returns the patch to apply to current, or null when the delta belongs to another track
// (identity mismatch) and must be skipped.
export function blocksDeltaPatch(current: Current, d: BlocksDelta): BlocksPatch | null {
  const evTrack = typeof d.spotify_track_id === "string" ? d.spotify_track_id : null;
  const curTrack = current.spotify_track_id ?? null;
  if (evTrack !== null && curTrack !== null && evTrack !== curTrack) return null;
  const samples: [string | number, [number, number]][] = Array.isArray(d.samples) ? d.samples : Object.entries((d.samples ?? {}) as Record<string, [number, number]>);
  const flagEntries: [string | number, string[]][] = Array.isArray(d.feature_flags) ? d.feature_flags : [];
  const live = { ...(current.waveform_live ?? {}) };
  for (const [k, v] of samples) live[String(k)] = v;
  const flags = { ...(current.waveform_flags ?? {}) };
  for (const [k, v] of flagEntries) flags[String(k)] = v;
  // D-519: the blocks delta also carries the daemon-evaluated values (key/mode/bpm)
  const patch: BlocksPatch = { waveform_live: live, waveform_blocks_collected: d.blocks_collected };
  if (flagEntries.length > 0) patch.waveform_flags = flags;
  if (d.bpm !== undefined && d.bpm !== null) patch.waveform_bpm = d.bpm;
  // D-573: the blocks delta also carries the live energy score (a missing field changes nothing)
  if (d.energy !== undefined) patch.waveform_energy = d.energy ?? null;
  if (d.track_key !== undefined && d.track_key !== null && d.track_mode !== undefined && d.track_mode !== null) {
    patch.waveform_key = { key: d.track_key, mode: d.track_mode };
  }
  return patch;
}
