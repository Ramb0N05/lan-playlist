// D-506: SSE stream (/api/public/status/stream) carries the live data of the current
// song in daemon mode - position per heartbeat beat and new waveform blocks as deltas.
// Events are merged into the shared ["public-status"] query cache, so the smoothed
// position (local extrapolation from the event + receive time), the waveform floor and
// the live waveform override all keep working unchanged. The status poll itself stays
// at STATUS_POLL_IDLE_MS (5 s); when the stream fails and cannot reconnect, the hook
// flags the fallback and statusRefetchInterval switches back to the D-492 1 s path.
import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { PublicStatus } from "../api/types";

let sseFallback = false;

// read by statusRefetchInterval (hooks/polling.ts) to pick the fallback poll interval
export function sseFallbackActive(): boolean {
  return sseFallback;
}

type CurrentPatch = Partial<NonNullable<PublicStatus["current"]>>;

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
      applyCurrent({
        position_ms: d.position_ms,
        progress_ms: d.position_ms,
        is_playing: d.is_playing,
        observed_at: d.observed_at,
        waveform_live: d.waveform_live,
        waveform_blocks_collected: d.blocks_collected,
        waveform_bpm: d.waveform_bpm,
      });
    });
    es.addEventListener("position", (ev) => {
      const d = parse(ev);
      applyCurrent({
        position_ms: d.position_ms,
        progress_ms: d.position_ms,
        is_playing: d.is_playing,
        observed_at: d.observed_at,
      });
    });
    es.addEventListener("blocks", (ev) => {
      const d = parse(ev);
      queryClient.setQueryData<PublicStatus>(["public-status"], (old) => {
        if (!old || !old.current) return old;
        const live = { ...(old.current.waveform_live ?? {}) };
        // the backend sends the delta as a list of [block_index, [l, r]] pairs
        const samples: [string | number, [number, number]][] = Array.isArray(d.samples) ? d.samples : Object.entries(d.samples ?? {});
        for (const [k, v] of samples) live[String(k)] = v;
        return { ...old, current: { ...old.current, waveform_live: live, waveform_blocks_collected: d.blocks_collected } };
      });
    });
    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) {
        // reconnect failed permanently -> fall back to the D-492 1 s poll path
        sseFallback = true;
        es.close();
      }
    };
    return () => es.close();
  }, [enabled, queryClient]);
}
