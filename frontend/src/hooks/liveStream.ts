// D-506: SSE stream (/api/public/status/stream) carries the live data of the current
// song in daemon mode - position per heartbeat beat and new waveform blocks as deltas.
// Events are merged into the shared ["public-status"] query cache, so the smoothed
// position (local extrapolation from the event + receive time), the waveform floor and
// the live waveform override all keep working unchanged. The status poll itself stays
// at STATUS_POLL_IDLE_MS (5 s); when the stream fails and cannot reconnect, the hook
// flags the fallback and statusRefetchInterval switches back to the D-492 1 s path.
import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { PublicStatus, WaveformEvent } from "../api/types";
import { trackChangePatch, type TrackChangeEvent } from "../lib/trackChange";
import { blocksDeltaPatch, stalePollOverlay, positionGuardState, LIVE_GUARD_KEYS, type BlocksDelta } from "../lib/liveBlocks";
import { waveformBatchPredicate } from "../lib/waveformInvalidate";
import { noteMeasuredLatencyMs } from "./polling";

let sseFallback = false;

// read by statusRefetchInterval (hooks/polling.ts) to pick the fallback poll interval
export function sseFallbackActive(): boolean {
  return sseFallback;
}

type CurrentPatch = Partial<NonNullable<PublicStatus["current"]>>;

// D-509: freshness of the newest SSE live data - a status poll answer with an older
// observed_at must not overwrite these fields again
let lastSseObservedAt: string | null = null;
let lastSsePatch: CurrentPatch | null = null;
// D-636: the live fields (waveform_live/record_mode/...) of the newest SSE state, kept
// separately from the identity guard - they are overlaid onto a stale poll answer ONLY
// when that answer belongs to a DIFFERENT (old) song, so the old song's live blocks can
// never leak into the new current; for a same-song poll the poll's own (DB-backed) live
// values stand, so a poll can never wipe newer SSE blocks either
let lastSseLivePatch: CurrentPatch | null = null;

export function useStatusStream(enabled: boolean) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (!enabled) return;
    // test hook: simulate a browser/endpoint without a working stream -> fallback
    if ((window as unknown as { __noSse?: boolean }).__noSse) {
      sseFallback = true;
      return;
    }
    const es = new EventSource("/api/public/status/stream");
    const applyCurrent = (patch: CurrentPatch) => {
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) =>
        old && old.current ? { ...old, current: { ...old.current, ...patch } } : old,
      );
    };
    const parse = (ev: Event) => JSON.parse((ev as MessageEvent).data);
    es.addEventListener("snapshot", (ev) => {
      const d = parse(ev);
      if (typeof d.latency_ms === "number") noteMeasuredLatencyMs(d.latency_ms); // D-521
      applyCurrent({
        position_ms: d.position_ms,
        progress_ms: d.position_ms,
        is_playing: d.is_playing,
        observed_at: d.observed_at,
        spotify_track_id: d.spotify_track_id ?? d.track_id ?? null,
        song_id: d.song_id ?? null,
        waveform_live: d.waveform_live,
        waveform_blocks_collected: d.blocks_collected,
        waveform_bpm: d.waveform_bpm,
        waveform_energy: d.waveform_energy ?? null, // D-549
        waveform_key: d.waveform_key ?? null, // D-515
        waveform_record_mode: d.waveform_record_mode ?? null, // D-544
        waveform_flags: d.waveform_flags ?? null, // D-572: live per-block feature flags
        waveform_events: Array.isArray(d.waveform_events) ? d.waveform_events : [], // D-599: latest daemon events in the snapshot
      });
      if (d.observed_at) lastSseObservedAt = d.observed_at;
    });
    es.addEventListener("waveform_events", (ev) => {
      // D-599: pushed daemon events (position/track_change/pause/play/shuffle/loop) -
      // state changes update the current song by push instead of only by poll
      const d = parse(ev);
      const events: WaveformEvent[] = Array.isArray(d.events) ? d.events : [];
      if (!events.length) return;
      let trackChange = false;
      let playingPatch: boolean | null = null;
      for (const e of events) {
        if (e.type === "track_change") trackChange = true;
        if (e.type === "pause" || e.type === "play") playingPatch = e.type === "play";
        if (e.type === "track_change" && typeof e.playing === "boolean") playingPatch = e.playing;
      }
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) => {
        if (!old || !old.current) return old;
        const patch: CurrentPatch = { waveform_events: events };
        if (playingPatch !== null) {
          patch.is_playing = playingPatch;
          patch.paused = !playingPatch;
        }
        return { ...old, current: { ...old.current, ...patch } };
      });
      if (trackChange) {
        // a track change event -> refetch the status immediately so the new current song
        // (title/artist/queue identity) arrives within one round trip
        queryClient.invalidateQueries({ queryKey: ["public-status"] });
        void queryClient.refetchQueries({ queryKey: ["public-status"] });
      }
    });
    es.addEventListener("track_change", (ev) => {
      // D-630: the backend pushes the new song identity directly on a song change -
      // apply it to the cached status immediately so the playhead switches within one
      // push (title/artist/track identity from the event), then refetch the full status
      // for queue/details/duration
      const d = parse(ev) as TrackChangeEvent;
      const patch = trackChangePatch(d);
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) => {
        if (!old || !old.current) return old;
        return { ...old, current: { ...old.current, ...patch } };
      });
      if (d.observed_at) lastSseObservedAt = d.observed_at;
      // D-632: the D-509 guard below must also protect the identity fields - a stale
      // poll answer (older observed_at, e.g. served before the device-row commit landed)
      // must not restore the OLD song's title/track id over the pushed event.
      // D-636: the live fields of the patch (reset values of the old song / the new song's
      // record mode from the event) go into the SEPARATE live guard - a stale poll answer
      // for the OLD song must not re-import the old song's waveform_live/record_mode into
      // the new current (the guard overlays them only on a cross-song poll answer).
      const guardPatch: CurrentPatch = {};
      const livePatch: CurrentPatch = {};
      for (const k of ["title", "artist", "spotify_track_id", "song_id", "is_playing", "paused", "position_ms", "progress_ms", "observed_at"] as const) {
        if (k in patch) (guardPatch as Record<string, unknown>)[k] = patch[k];
      }
      for (const k of LIVE_GUARD_KEYS) {
        if (k in patch) (livePatch as Record<string, unknown>)[k] = patch[k];
      }
      lastSsePatch = { ...(lastSsePatch ?? {}), ...guardPatch };
      lastSseLivePatch = { ...(lastSseLivePatch ?? {}), ...livePatch };
      queryClient.invalidateQueries({ queryKey: ["public-status"] });
      void queryClient.refetchQueries({ queryKey: ["public-status"] });
    });
    es.addEventListener("waveform_finalized", (ev) => {
      // D-633: the backend finalizes a finished play after its background commit and
      // pushes the track id - invalidate exactly the waveform batches containing that
      // track, so the previous song's card loads the final wave (staleTime is 30 min,
      // without this the finalized wave would never be refetched)
      const d = parse(ev);
      const trackId = typeof d.spotify_track_id === "string" ? d.spotify_track_id : null;
      if (!trackId) return;
      queryClient.invalidateQueries({ queryKey: ["waveforms"], predicate: waveformBatchPredicate(trackId) });
    });
    es.addEventListener("position", (ev) => {
      const d = parse(ev);
      // D-521: the measured transport delay of the beat replaces the fixed lead
      // (EWMA-smoothed, clamp 0..3000 ms in noteMeasuredLatencyMs)
      if (typeof d.latency_ms === "number") noteMeasuredLatencyMs(d.latency_ms);
      // D-509: apply only when the event's track identity matches the current song;
      // a stale event (song already changed) must not patch its position into the old
      // current object - refetch the status instead so the identity catches up
      let mismatch = false;
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) => {
        if (!old || !old.current) return old; // nothing to patch -> no refetch needed
        const evTrack = d.spotify_track_id ?? null;
        const curTrack = old.current.spotify_track_id ?? null;
        const sameTrack = evTrack === null ? curTrack === null : evTrack === curTrack;
        if (!sameTrack) {
          mismatch = true;
          return old;
        }
        return {
          ...old,
          current: {
            ...old.current,
            position_ms: d.position_ms,
            progress_ms: d.position_ms,
            is_playing: d.is_playing,
            observed_at: d.observed_at,
          },
        };
      });
      // D-632: merge (not replace) so identity fields pushed by an earlier track_change
      // stay in the guard patch. D-639: only an APPLIED event enters the guard - a rejected
      // (mismatched) event must not update lastSseObservedAt/lastSsePatch, otherwise the
      // D-509 overlay would patch the old song's stale position into the new song's current
      // on the next poll/refetch answer
      const guard = positionGuardState({ patch: lastSsePatch, observedAt: lastSseObservedAt }, d, mismatch);
      lastSsePatch = guard.patch;
      lastSseObservedAt = guard.observedAt;
      if (mismatch) {
        // D-585: song change seen via the event identity - refetch the status IMMEDIATELY
        // (not only at the next poll tick) so the playhead snaps to the new song within one
        // round trip; the mismatch protection above is unchanged (the old current object is
        // never patched with the foreign position)
        queryClient.invalidateQueries({ queryKey: ["public-status"] });
        void queryClient.refetchQueries({ queryKey: ["public-status"] });
      }
    });
    es.addEventListener("blocks", (ev) => {
      const d = parse(ev) as BlocksDelta;
      // D-636: the delta carries the track it belongs to - a delta of ANOTHER song (e.g.
      // a late delta of the previous song after a track change) must not be merged into
      // the current live wave; the pure builder returns null on an identity mismatch.
      // D-632/D-636: every applied delta is also merged into the D-509 guard patch, so a
      // stale poll answer can never wipe or replace the newest live blocks either.
      const applied: { patch: CurrentPatch | null } = { patch: null };
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) => {
        if (!old || !old.current) return old;
        const patch = blocksDeltaPatch(old.current, d);
        if (patch === null) return old;
        applied.patch = patch;
        return { ...old, current: { ...old.current, ...patch } };
      });
      if (applied.patch !== null) {
        // D-636: applied deltas update the live guard, so a cross-song stale poll answer
        // is overlaid with the NEWEST live blocks of the current song
        lastSseLivePatch = { ...(lastSseLivePatch ?? {}), ...applied.patch };
      }
    });
    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) {
        // reconnect failed permanently -> fall back to the D-492 1 s poll path
        sseFallback = true;
        es.close();
      }
    };
    // D-509: guard against in-flight poll answers - a fetched status whose
    // current.observed_at is older than the newest SSE event must not overwrite the
    // newer live fields (position, observed_at) delivered by the stream
    let guarding = false;
    const unsubscribe = queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.query.queryKey[0] !== "public-status") return;
      if (event.action.type !== "success" || event.action.manual) return; // only real fetches (poll answers)
      if (guarding || !lastSseObservedAt || !lastSsePatch) return;
      const data = event.query.state.data as PublicStatus | undefined;
      // D-636/F1/F2: a stale poll answer (older observed_at than the newest SSE event) is
      // overlaid with the SSE guards - always the identity fields, and the live fields too: on
      // a cross-song answer (the old song) the live guard wins outright so the old song's
      // blocks/mode cannot leak into the new current; on a same-song answer the poll's own
      // DB-backed live values are unioned with the live guard, so a stale answer served
      // before the background merge committed (e.g. the refetch right after a track_change)
      // can never wipe the new song's newer SSE blocks.
      const overlay: CurrentPatch | null = stalePollOverlay(data?.current, lastSseObservedAt, lastSsePatch, lastSseLivePatch);
      if (overlay === null) return;
      guarding = true;
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) =>
        old && old.current ? { ...old, current: { ...old.current, ...overlay, observed_at: lastSseObservedAt } } : old,
      );
      guarding = false;
    });
    return () => {
      unsubscribe();
      es.close();
    };
  }, [enabled, queryClient]);
}
