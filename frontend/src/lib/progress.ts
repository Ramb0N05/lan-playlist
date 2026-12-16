// Pure progress-easing helpers (no React imports) so they are unit-testable with plain
// Node - see frontend/tests/progress_unit_check.mjs, wired into ui_dom_check.py.

// D-488: seek/correction decision tree for the smoothed display value.
// - not playing -> frozen at the server value
// - forward jump > SEEK_JUMP_MS -> snap directly (seek)
// - backward jump > SEEK_JUMP_MS -> snap directly (seek back / song change)
// - otherwise the display advances locally at exactly playback tempo (displayed += dt
//   per frame) and only the deviation between the local line and the target line is
//   eased with the smooth window; while playing the displayed value never falls
//   (monotonic), so poll corrections never cause a visible backwards jump
export const SEEK_JUMP_MS = 5_000;
// easing window for small poll corrections (~1.5 s, no visible jump)
export const SMOOTH_WINDOW_MS = 1_500;

// D-532: the easing acts ONLY on the correction error, never on the absolute position.
// The old variant eased the whole (target - displayed) gap while the target itself
// kept advancing with elapsed time, so the display permanently lagged a full
// SMOOTH_WINDOW_MS (~1.5 s) behind the real playback speed. Now the local line
// advances at exactly playback tempo (displayed += dt per frame) and just the error
// is eased: correction = (target - next) * min(1, dt / SMOOTH_WINDOW_MS) - a constant
// target speed therefore yields zero lag, and a poll correction decays over the
// 1.5 s window.
export function smoothStepMs(displayed: number, target: number, dtMs: number, isPlaying: boolean): number {
  if (!isPlaying) return target;
  if (target - displayed > SEEK_JUMP_MS) return target;
  if (displayed - target > SEEK_JUMP_MS) return target;
  const dt = Math.max(0, dtMs);
  let next = displayed + dt; // local line advances exactly with playback tempo
  const correction = (target - next) * Math.min(1, dt / SMOOTH_WINDOW_MS);
  next += correction; // easing only on the correction error, never on the position
  if (next < displayed) next = displayed; // monotonic while playing
  return next;
}

// clamp a smoothed display value onto [0, duration] (duration 0 = unclamped upper end)
export function clampDisplayedMs(value: number, durationMs: number): number {
  const v = Math.max(0, value);
  return durationMs > 0 ? Math.min(v, durationMs) : v;
}
