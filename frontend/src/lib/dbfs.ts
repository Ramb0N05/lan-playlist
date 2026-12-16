// D-543: pure dBFS logic (the unit is dBFS throughout - the spelling "dBF" in a formula
// would be a typo). Node-testable like lib/progress.ts (frontend/tests/dbfs_unit_check.mjs).
// The daemon records raw [l, r] RMS pairs 0..1 per 100 ms block (null = gap, D-481); the
// mono block level is (l + r) / 2 and dBFS = 20 * log10(level); level <= 0 -> no value.

export type RawDbfsValue = [number, number] | number | null;

export function blockLevelDbfs(pair: [number, number] | number): number | null {
  const l = Array.isArray(pair) ? pair[0] : pair;
  const r = Array.isArray(pair) ? pair[1] : pair;
  const level = (l + r) / 2;
  if (!(level > 0)) return null; // level <= 0 (incl. NaN) -> no value
  return 20 * Math.log10(level);
}

function medianOf(vals: number[]): number | null {
  if (!vals.length) return null;
  const s = [...vals].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 === 1 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

// median of the dBFS values of ALL present blocks of the song (null blocks skipped);
// no values at all -> null
export function medianDbfs(rawValues: readonly RawDbfsValue[]): number | null {
  const vals: number[] = [];
  for (const v of rawValues) {
    if (v === null || v === undefined) continue;
    const d = blockLevelDbfs(v);
    if (d !== null) vals.push(d);
  }
  return medianOf(vals);
}

// dBFS at the playhead: median over the window [i-2, i+2] around the playhead block
// i = floor(progressMs / 100), clamped to [0, N-1] at the song start/end (so the window
// always covers at least three block positions while that many exist). Special case
// initialRecording: median over the last min(5, present) recorded blocks up to and
// including i (e.g. playhead block 35 -> blocks 31..35 when all are present, instead of
// the normal window 33..37). Fewer than three blocks present -> median over what exists;
// no values at all -> null.
export function currentDbfs(rawValues: readonly RawDbfsValue[], playheadBlock: number, initialRecording = false): number | null {
  const n = rawValues.length;
  if (n === 0) return null;
  const i = Math.max(0, Math.min(n - 1, Math.floor(playheadBlock)));
  let window: number[];
  if (initialRecording) {
    const present: number[] = [];
    for (let j = 0; j <= i; j++) if (rawValues[j] !== null && rawValues[j] !== undefined) present.push(j);
    window = present.slice(-5); // last min(5, present) recorded blocks
  } else {
    const lo = Math.max(0, i - 2);
    const hi = Math.min(n - 1, i + 2);
    window = [];
    for (let j = lo; j <= hi; j++) if (rawValues[j] !== null && rawValues[j] !== undefined) window.push(j);
  }
  const vals: number[] = [];
  for (const j of window) {
    const v = rawValues[j];
    if (v === null || v === undefined) continue;
    const d = blockLevelDbfs(v);
    if (d !== null) vals.push(d);
  }
  return medianOf(vals);
}

// one decimal place, German decimal comma, ASCII hyphen-minus (e.g. "-18,3")
export function formatDbfs(v: number): string {
  return (Math.round(v * 10) / 10).toFixed(1).replace(".", ",");
}
