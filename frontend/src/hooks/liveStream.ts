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
      // must not restore the OLD song's title/track id over the pushed event. Only the
      // identity/position fields join the guard; waveform_live & co. stay out so a
      // replayed guard can never wipe live blocks delivered after the event.
      const guardPatch: CurrentPatch = {};
      for (const k of ["title", "artist", "spotify_track_id", "song_id", "is_playing", "paused", "position_ms", "progress_ms", "observed_at"] as const) {
        if (k in patch) (guardPatch as Record<string, unknown>)[k] = patch[k];
      }
      lastSsePatch = { ...(lastSsePatch ?? {}), ...guardPatch };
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
      if (d.observed_at) lastSseObservedAt = d.observed_at;
      // D-632: merge (not replace) so identity fields pushed by an earlier track_change
      // stay in the guard patch
      lastSsePatch = {
        ...(lastSsePatch ?? {}),
        position_ms: d.position_ms,
        progress_ms: d.position_ms,
        is_playing: d.is_playing,
        observed_at: d.observed_at,
      };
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
      const d = parse(ev);
      // the backend sends the delta as a list of [block_index, [l, r]] pairs
      const samples: [string | number, [number, number]][] = Array.isArray(d.samples) ? d.samples : Object.entries(d.samples ?? {});
      // D-572: the blocks delta also carries the per-block feature flags [block_index, [flags]]
      const flagEntries: [string | number, string[]][] = Array.isArray(d.feature_flags) ? d.feature_flags : [];
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) => {
        if (!old || !old.current) return old;
        const live = { ...(old.current.waveform_live ?? {}) };
        for (const [k, v] of samples) live[String(k)] = v;
        const flags = { ...(old.current.waveform_flags ?? {}) };
        for (const [k, v] of flagEntries) flags[String(k)] = v;
        // D-519: the blocks delta also carries the daemon-evaluated values (key/mode/bpm)
        const patch: CurrentPatch = { waveform_live: live, waveform_blocks_collected: d.blocks_collected };
        if (flagEntries.length > 0) patch.waveform_flags = flags;
        if (d.bpm !== undefined && d.bpm !== null) patch.waveform_bpm = d.bpm;
        // D-573: the blocks delta also carries the live energy score (recomputed by the
        // backend after every merge_samples); a missing field changes nothing (backwards compatible)
        if (d.energy !== undefined) patch.waveform_energy = d.energy ?? null;
        if (d.track_key !== undefined && d.track_key !== null && d.track_mode !== undefined && d.track_mode !== null) {
          patch.waveform_key = { key: d.track_key, mode: d.track_mode };
        }
        return { ...old, current: { ...old.current, ...patch } };
      });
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
      const cur = data?.current?.observed_at;
      if (!cur || cur >= lastSseObservedAt) return;
      guarding = true;
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) =>
        old && old.current ? { ...old, current: { ...old.current, ...lastSsePatch, observed_at: lastSseObservedAt } } : old,
      );
      guarding = false;
    });
    return () => {
      unsubscribe();
      es.close();
    };
  }, [enabled, queryClient]);
}
