// B3: unit check of the adaptive status-poll interval (frontend/src/lib/statusPoll.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. D-492: 1 s while a recording is needed and SSE is not live; else 5 s.
// B3: 1 s during the last 3 s of the current song (song-change snap in SSE-fallback).
import { statusPollIntervalMs, STATUS_POLL_IDLE_MS, STATUS_POLL_RECORDING_MS, B3_SONG_END_POLL_MS, B3_SONG_END_WINDOW_MS } from "../src/lib/statusPoll.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// idle: no recording need, SSE live -> 5 s
assert(statusPollIntervalMs(null, false, true) === STATUS_POLL_IDLE_MS, "idle without current -> 5 s");
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 200_000, position_ms: 1000 }, false, true) === STATUS_POLL_IDLE_MS, "mid-song -> 5 s");

// D-492: recording needed and SSE not live -> 1 s
assert(statusPollIntervalMs(null, true, false) === STATUS_POLL_RECORDING_MS, "recording needed, no SSE -> 1 s");
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 200_000, position_ms: 1000 }, true, true) === STATUS_POLL_IDLE_MS, "recording needed but SSE live -> 5 s");

// B3: last 3 s of the current song -> 1 s (even with SSE live, so the poll fallback snaps too)
assert(B3_SONG_END_WINDOW_MS === 3000 && B3_SONG_END_POLL_MS === 1000, "B3 constants: window 3 s, poll 1 s");
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 200_000, position_ms: 197_500 }, false, true) === B3_SONG_END_POLL_MS, "2.5 s remaining -> 1 s");
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 200_000, position_ms: 197_000 }, false, true) === B3_SONG_END_POLL_MS, "exactly 3 s remaining -> 1 s");
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 200_000, position_ms: 196_999 }, false, true) === STATUS_POLL_IDLE_MS, "3.001 s remaining -> 5 s");
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 200_000, position_ms: 200_000 }, false, true) === B3_SONG_END_POLL_MS, "at the end -> 1 s");
// paused -> no 1 s window (progress frozen, no song end approaching)
assert(statusPollIntervalMs({ is_playing: false, duration_ms: 200_000, position_ms: 199_000 }, false, true) === STATUS_POLL_IDLE_MS, "paused in last 3 s -> 5 s");
// progress_ms fallback when position_ms is missing
assert(statusPollIntervalMs({ is_playing: true, duration_ms: 10_000, progress_ms: 8_000 }, false, true) === B3_SONG_END_POLL_MS, "progress_ms fallback: 2 s remaining -> 1 s");

if (failures) {
  console.error(`${failures} status_poll check(s) failed`);
  process.exit(1);
}
console.log("status_poll_unit_check: all checks passed");
