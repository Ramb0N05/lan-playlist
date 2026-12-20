// Pure status-poll interval decision (node-testable like lib/progress.ts) - used by
// hooks/polling.ts statusRefetchInterval. D-492: 1 s while a daemon recording is needed
// and the SSE stream is not live; otherwise 5 s idle. B3: during the last 3 s of the
// currently playing song the interval drops to 1 s, so the song change snaps promptly
// even in SSE-fallback mode (5 s idle poll).

export const STATUS_POLL_RECORDING_MS = 1_000;
export const STATUS_POLL_IDLE_MS = 5_000;
export const B3_SONG_END_WINDOW_MS = 3_000;
export const B3_SONG_END_POLL_MS = 1_000;

export interface StatusPollCurrent {
  is_playing: boolean;
  duration_ms: number;
  position_ms?: number | null;
  progress_ms?: number | null;
}

export function statusPollIntervalMs(
  current: StatusPollCurrent | null | undefined,
  recordingNeeded: boolean,
  sseLive: boolean,
): number {
  if (recordingNeeded && !sseLive) return STATUS_POLL_RECORDING_MS;
  // B3: last 3 s of the current song -> 1 s poll
  if (current && current.is_playing && current.duration_ms > 0) {
    const serverPos = current.position_ms ?? current.progress_ms ?? 0;
    const remaining = current.duration_ms - serverPos;
    if (remaining <= B3_SONG_END_WINDOW_MS) return B3_SONG_END_POLL_MS;
  }
  return STATUS_POLL_IDLE_MS;
}
