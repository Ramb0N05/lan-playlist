// D-628: unit check of the targeted waveform invalidation predicate
// (frontend/src/lib/waveformInvalidate.ts) - run with plain Node (type stripping),
// wired into ui_dom_check.py so it runs in the ui-tests CI job. On a song change only
// the ["waveforms", ...ids] batches containing the PREVIOUS track are matched; batches of
// the new song (and unrelated ones) must not be invalidated.
import { waveformBatchPredicate } from "../src/lib/waveformInvalidate.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// 1) batches containing the previous track match, others do not
{
  const pred = waveformBatchPredicate("t1");
  assert(pred({ queryKey: ["waveforms", "t1", "t2", "t3"] }) === true, "batch with t1 matches");
  assert(pred({ queryKey: ["waveforms", "t4", "t5"] }) === false, "batch without t1 does not match");
  assert(pred({ queryKey: ["waveforms", "t2", "t1"] }) === true, "t1 anywhere in the batch matches");
  assert(pred({ queryKey: ["waveforms"] }) === false, "empty batch does not match");
  assert(pred({ queryKey: ["waveforms", "t10"] }) === false, "prefix-only id (t10) does not match t1");
  assert(pred({ queryKey: ["public-status"] }) === false, "non-waveform key does not match");
}

// 2) new song's batches stay untouched when the previous song changes away
{
  const pred = waveformBatchPredicate("t2");
  assert(pred({ queryKey: ["waveforms", "t2", "t9"] }) === true, "old song batch matches");
  assert(pred({ queryKey: ["waveforms", "t3", "t4"] }) === false, "new song batch (no t2) stays cached");
}

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("waveform_invalidate_unit_check: all assertions passed");
