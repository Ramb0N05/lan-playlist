// W1: unit check of the waveform batch queue (frontend/src/lib/waveformBatchQueue.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. Covers: batch size 3, current song first, dedupe; max 3 parallel
// batches (FIFO enablement over the cache, fresh batches consume no slot); the promise
// worker queue runs FIFO with at most 3 in flight and a failing batch never stops
// the chain.
import { computeBatchEnablement, planWaveformBatches, runWaveformBatchQueue, WAVEFORM_BATCH_SIZE, WAVEFORM_MAX_PARALLEL } from "../src/lib/waveformBatchQueue.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

// 1) batch size 3: 7 ids -> [3, 3, 1], queue order preserved
{
  const batches = planWaveformBatches(["a", "b", "c", "d", "e", "f", "g"]);
  eq(batches, [["a", "b", "c"], ["d", "e", "f"], ["g"]], "batch size 3, queue order");
  eq(WAVEFORM_BATCH_SIZE, 3, "WAVEFORM_BATCH_SIZE is 3");
  eq(WAVEFORM_MAX_PARALLEL, 3, "WAVEFORM_MAX_PARALLEL is 3");
}

// 2) current song first, then queue order; duplicates and nullish dropped
{
  const batches = planWaveformBatches(["a", "b", "c", "d"], "c");
  eq(batches, [["c", "a", "b"], ["d"]], "current song first, rest in queue order");
  const dup = planWaveformBatches(["x", null, "x", undefined, "y", ""], "y");
  eq(dup, [["y", "x"]], "dedupe + nullish filtered");
  eq(planWaveformBatches([], "z"), [], "empty ids -> no batches");
  eq(planWaveformBatches(["a"], "not-present"), [["a"]], "unknown currentId ignored");
}

// 3) enablement: at most 3 non-fresh batches enabled, FIFO; fresh batches are skipped and consume no slot
{
  const en = computeBatchEnablement([{ fresh: false }, { fresh: false }, { fresh: false }, { fresh: false }, { fresh: false }]);
  eq(en, [true, true, true, false, false], "max 3 parallel, FIFO");
  const en2 = computeBatchEnablement([{ fresh: true }, { fresh: false }, { fresh: false }, { fresh: false }, { fresh: false }]);
  eq(en2, [false, true, true, true, false], "fresh batch consumes no slot, next 3 enabled");
  eq(computeBatchEnablement([{ fresh: true }, { fresh: true }]), [false, false], "all fresh -> nothing enabled");
}

// 4) worker queue: FIFO start order, at most 3 in flight, all batches settle
{
  const batches = planWaveformBatches(["a", "b", "c", "d", "e", "f", "g"]); // 3 batches
  const started = [];
  let inFlight = 0;
  let maxInFlight = 0;
  const settled = [];
  await runWaveformBatchQueue(batches, async (batch) => {
    started.push(batch.join(","));
    inFlight++;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise((r) => setTimeout(r, 10));
    inFlight--;
    return batch.length;
  }, { onSettled: (s) => settled.push(s.batch.join(",")) });
  eq(started, ["a,b,c", "d,e,f", "g"], "FIFO start order");
  eq(maxInFlight, 3, "at most 3 batches in flight");
  eq(settled, ["a,b,c", "d,e,f", "g"], "all batches settled");
}

// 5) error resilience: a failing batch does not stop the chain, reported via onSettled
{
  const batches = [["a"], ["b"], ["c"], ["d"]];
  const settled = [];
  await runWaveformBatchQueue(batches, async (batch) => {
    if (batch[0] === "b") throw new Error("boom");
    await new Promise((r) => setTimeout(r, 5));
    return batch[0];
  }, { onSettled: (s) => settled.push({ batch: s.batch[0], ok: s.result, err: s.error ? String(s.error) : null }) });
  const byBatch = Object.fromEntries(settled.map((s) => [s.batch, s]));
  eq(byBatch["a"], { batch: "a", ok: "a", err: null }, "batch a settled ok");
  eq(byBatch["b"], { batch: "b", ok: null, err: "Error: boom" }, "failing batch reported with error");
  eq(byBatch["c"], { batch: "c", ok: "c", err: null }, "batch c settled ok after the failure");
  eq(byBatch["d"], { batch: "d", ok: "d", err: null }, "batch d settled ok after the failure");
  eq(settled.length, 4, "all 4 batches settled despite the failure");
}

if (failures > 0) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("waveform_batch_queue_unit_check: all checks passed");
