// D-629: unit check of the recording-active decision (frontend/src/lib/waveformLive.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. A recording is active whenever a record mode is reported, regardless
// of the row status - the placeholder must show while the status is still null/"partial"
// (previously only "growing" counted, so the placeholder appeared only intermittently).
import { isRecordingActive } from "../src/lib/waveformLive.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// 1) record mode reported -> active, independent of the status field
assert(isRecordingActive({ waveform_record_mode: "initial" }) === true, "initial mode -> active (status null)");
assert(isRecordingActive({ waveform_record_mode: "full_revalidation" }) === true, "full_revalidation -> active");
assert(isRecordingActive({ waveform_record_mode: "partial_refetch" }) === true, "partial_refetch -> active");
// 2) no record mode -> not active, whatever the status
assert(isRecordingActive({ waveform_record_mode: null }) === false, "mode null -> not active");
assert(isRecordingActive({ waveform_record_mode: undefined }) === false, "mode undefined -> not active");
assert(isRecordingActive(null) === false, "no current -> not active");
assert(isRecordingActive(undefined) === false, "undefined current -> not active");
assert(isRecordingActive({}) === false, "empty current -> not active");

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("waveform_live_unit_check: all assertions passed");
