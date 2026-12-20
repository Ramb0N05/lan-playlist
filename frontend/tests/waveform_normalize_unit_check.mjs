// B1: unit check of the waveform display normalization
// (frontend/src/lib/waveformNormalize.ts) - run with plain Node (type stripping), wired
// into ui_dom_check.py so it runs in the ui-tests CI job. B1: live recording values are
// max-normalized exactly like stored waves (pure display scaling); the persisted raw
// values stay untouched. Covers: per-channel max -> 0..255, null gaps stay null,
// mono buckets upmixed to [v, v], silence (max = 0) -> all 0 without division by zero.
import { normalizeWaveValues } from "../src/lib/waveformNormalize.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

// 1) B1: per-channel max normalization over all values - each channel's max maps to 255
{
  const out = normalizeWaveValues([[0.5, 0.25], [1.0, 0.5], [0.1, 0.1]]);
  // l channel: max 1.0 -> [128, 255, 26]; r channel: max 0.5 -> [128, 255, 51]
  eq(out, [[128, 128], [255, 255], [26, 51]], "B1: per-channel max normalization, each channel max -> 255");
}

// 2) mono api buckets (0..255 already) upmix to [v, v] and pass through at max 255
{
  const out = normalizeWaveValues([255, 128, 0]);
  eq(out, [[255, 255], [128, 128], [0, 0]], "api-mode mono buckets upmixed to [v, v]");
}

// 3) null gaps stay null and do not count toward the max
{
  const out = normalizeWaveValues([null, [0.5, 0.5], null]);
  eq(out, [null, [255, 255], null], "null gaps stay null");
}

// 4) silence (max = 0) -> all present values 0, no division by zero
{
  const out = normalizeWaveValues([[0, 0], [0, 0], null]);
  eq(out, [[0, 0], [0, 0], null], "max = 0 -> all 0, no NaN");
}

// 5) single block normalizes to full height in both channels (each channel's own max)
{
  const out = normalizeWaveValues([[0.3, 0.9]]);
  eq(out, [[255, 255]], "single block: each channel's own max -> 255");
}

if (failures) {
  console.error(`${failures} waveform normalize check(s) failed`);
  process.exit(1);
}
console.log("waveform_normalize_unit_check: all checks passed");
