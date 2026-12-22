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

// D-636/F1/F2: the live fields of the newest SSE state that the D-509 guard must protect
// against stale status poll answers (hooks/liveStream.ts lastSseLivePatch)
export const LIVE_GUARD_KEYS = [
  "waveform_live",
  "waveform_blocks_collected",
  "waveform_flags",
  "waveform_record_mode",
  "waveform_recording_status",
  "waveform_key",
  "waveform_bpm",
  "waveform_energy",
] as const;

// F1/F2: overlay for a stale status poll answer (its current.observed_at is older than the
// newest SSE event). Identity/position fields always come from the SSE identity guard. Live
// fields: on a cross-song answer (the OLD song) the SSE live guard wins outright, so the old
// song's blocks/mode can never leak into the new current; on a SAME-SONG answer the poll's
// DB-backed live values are merged with the guard (union of live blocks, max frontier, guard
// wins the scalar live fields) - a stale answer served before the background merge committed
// (empty waveform_live, e.g. the refetch right after a track_change) must never wipe newer
// SSE blocks. Returns null when the poll answer is not stale (nothing to overlay).
export function stalePollOverlay(
  pollCurrent: Current | null | undefined,
  lastSseObservedAt: string | null,
  lastSsePatch: Partial<Current> | null,
  lastSseLivePatch: BlocksPatch | null,
): BlocksPatch | null {
  const cur = pollCurrent?.observed_at;
  if (!cur || !lastSseObservedAt || cur >= lastSseObservedAt) return null;
  const guardTrack = (lastSsePatch?.spotify_track_id ?? null) as string | null;
  const pollTrack = (pollCurrent?.spotify_track_id ?? null) as string | null;
  const crossSong = pollTrack !== guardTrack;
  const overlay: Record<string, unknown> = { ...(lastSsePatch ?? {}) };
  if (crossSong || !lastSseLivePatch) {
    Object.assign(overlay, lastSseLivePatch ?? {});
    return overlay as BlocksPatch;
  }
  const pollLive = (pollCurrent?.waveform_live ?? {}) as Record<string, unknown>;
  const guardLive = (lastSseLivePatch.waveform_live ?? {}) as Record<string, unknown>;
  overlay.waveform_live = { ...pollLive, ...guardLive };
  const pc = pollCurrent?.waveform_blocks_collected;
  const gc = lastSseLivePatch.waveform_blocks_collected;
  const pollCollected = typeof pc === "number" ? pc : 0;
  const guardCollected = typeof gc === "number" ? gc : 0;
  overlay.waveform_blocks_collected = Math.max(pollCollected, guardCollected);
  for (const k of LIVE_GUARD_KEYS) {
    if (k === "waveform_live" || k === "waveform_blocks_collected") continue;
    if (k in lastSseLivePatch) overlay[k] = lastSseLivePatch[k];
  }
  return overlay as BlocksPatch;
}

// D-639 (F2 residual): guard bookkeeping of a position SSE event. A REJECTED event
// (track identity mismatch with the current song) must NOT enter the D-509 guard - if it
// did, the guard would overlay the old song's stale position fields into the NEW song's
// current on the next poll/refetch answer (whose observed_at is older than the rejected
// event's publish time). Only an applied event updates the guard.
export interface PositionEventData {
  position_ms?: number | null;
  is_playing?: boolean;
  observed_at?: string | null;
}

export function positionGuardState(
  last: { patch: Partial<Current> | null; observedAt: string | null },
  d: PositionEventData,
  mismatch: boolean,
): { patch: Partial<Current> | null; observedAt: string | null } {
  if (mismatch) return last;
  return {
    patch: {
      ...(last.patch ?? {}),
      position_ms: d.position_ms ?? undefined,
      progress_ms: d.position_ms ?? undefined,
      is_playing: d.is_playing ?? undefined,
      observed_at: d.observed_at ?? undefined,
    },
    observedAt: d.observed_at ?? last.observedAt,
  };
}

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
