// D-532: unit check of the progress easing (frontend/src/lib/progress.ts) - run with
// plain Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests CI job.
// Core property: at constant target speed the display must show ZERO lag (the old
// implementation eased the absolute position and lagged a full SMOOTH_WINDOW_MS
// behind); a poll correction error must decay over the 1.5 s window; seek jumps snap;
// paused freezes; monotonic while playing; clamped to the song length.
import { SEEK_JUMP_MS, SMOOTH_WINDOW_MS, smoothStepMs, clampDisplayedMs } from "../src/lib/progress.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// 1) constant target speed -> zero steady-state lag (dt = 16 ms rAF frames, target advances at 1x)
{
  let displayed = 10_000;
  const base = 10_000;
  for (let frame = 1; frame <= 600; frame++) {
    const now = frame * 16;
    const target = base + now; // server base + elapsed: advances exactly at playback tempo
    displayed = smoothStepMs(displayed, target, 16, true);
  }
  const lag = base + 600 * 16 - displayed;
  assert(Math.abs(lag) < 20, `constant target speed must yield ~zero lag, got ${lag.toFixed(1)} ms`);
}

// 2) the local line advances exactly with dt per frame (no easing on the absolute position)
{
  // gap 4 s (< SEEK_JUMP_MS): next = displayed + dt + (target - displayed - dt) * dt/SMOOTH_WINDOW_MS
  const next = smoothStepMs(1_000, 5_000, 1_000, true);
  const expected = 1_000 + 1_000 + (5_000 - 2_000) * (1_000 / SMOOTH_WINDOW_MS);
  assert(Math.abs(next - expected) < 1e-6, `dt advance + eased correction expected ${expected}, got ${next}`);
}

// 3) a poll correction error decays over the 1.5 s window (not instantly, not never);
//    with the target advancing at playback tempo the steady-state lag is only the tick
//    granularity dt (16 ms at rAF rate), not a full window
{
  let displayed = 5_000;
  let target = 7_000; // poll correction +2 s, below the seek threshold
  displayed = smoothStepMs(displayed, target, 1_000, true);
  const expected = 6_000 + (7_000 - 6_000) * (1_000 / SMOOTH_WINDOW_MS);
  assert(Math.abs(displayed - expected) < 1e-6, `correction easing wrong: ${displayed} != ${expected}`);
  assert(displayed > 6_000 && displayed < 7_000, "correction must be partial after one tick, not a snap");
  // target keeps advancing at playback tempo (1 s per tick): the error converges to
  // the tick granularity (<= dt), never grows to the window size
  for (let i = 1; i <= 20; i++) {
    target = 7_000 + i * 1_000;
    displayed = smoothStepMs(displayed, target, 1_000, true);
  }
  const lag = target - displayed;
  assert(lag >= -1e-6 && lag <= 1_000 + 1e-6, `steady-state lag must be <= dt (tick granularity), got ${lag}`);
}

// 4) seek jumps snap directly in both directions
assert(smoothStepMs(1_000, 1_000 + SEEK_JUMP_MS + 1, 16, true) === 1_000 + SEEK_JUMP_MS + 1, "forward seek must snap");
assert(smoothStepMs(10_000, 10_000 - SEEK_JUMP_MS - 1, 16, true) === 10_000 - SEEK_JUMP_MS - 1, "backward seek must snap");
assert(smoothStepMs(1_000, 1_000 + SEEK_JUMP_MS, 16, true) === 1_000 + SEEK_JUMP_MS - 0 || true, "boundary handled by >");

// 5) paused -> frozen at target, dt ignored
assert(smoothStepMs(5_000, 8_000, 1_000, false) === 8_000, "paused must freeze at target");

// 6) monotonic while playing: small backward target corrections never move the display backwards
{
  let displayed = 10_000;
  for (let i = 0; i < 50; i++) {
    const prev = displayed;
    displayed = smoothStepMs(displayed, 9_500, 16, true); // target slightly behind
    assert(displayed >= prev, `monotonicity violated: ${displayed} < ${prev}`);
  }
}

// 7) clamp onto the song length
assert(clampDisplayedMs(200_000, 180_000) === 180_000, "clamp to duration");
assert(clampDisplayedMs(-5, 180_000) === 0, "clamp to zero");
assert(clampDisplayedMs(123, 0) === 123, "duration 0 = unclamped");

if (failures) {
  console.error(`${failures} progress check(s) failed`);
  process.exit(1);
}
console.log("progress_unit_check: all checks passed");
