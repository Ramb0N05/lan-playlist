// Unit check of the volume schedule helpers (frontend/src/lib/volumeSchedule.ts) - run
// with plain Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests
// CI job. Covers: interpolatePercent (0/1 point, linear, wrap-around over midnight,
// minute-exact edges, clamping), snapMinute, validatePoints, x/y mapping without
// rounding drift. Same interpolation semantics as the backend resolve_schedule_percent.
import {
  MINUTES_PER_DAY,
  clampPercent,
  interpolatePercent,
  minuteToX,
  percentToY,
  snapMinute,
  sortPoints,
  validatePoints,
  xToMinute,
  yToPercent,
} from "../src/lib/volumeSchedule.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

eq(MINUTES_PER_DAY, 1440, "minutes per day");

// clamp
eq(clampPercent(-5), 0, "clamp low");
eq(clampPercent(105), 100, "clamp high");
eq(clampPercent(50.4), 50, "clamp rounds");

// interpolatePercent: 0/1 point
eq(interpolatePercent([], 100), null, "0 points -> null");
eq(interpolatePercent([{ minute: 500, percent: 42 }], 100), 42, "1 point -> constant");
eq(interpolatePercent([{ minute: 500, percent: 42 }], 0), 42, "1 point constant at minute 0");

// linear between two points: 00:00=100 and 12:00=0 -> 06:00=50
eq(interpolatePercent([{ minute: 0, percent: 100 }, { minute: 720, percent: 0 }], 360), 50, "linear midpoint");
eq(interpolatePercent([{ minute: 0, percent: 100 }, { minute: 720, percent: 0 }], 0), 100, "exact first point");
eq(interpolatePercent([{ minute: 0, percent: 100 }, { minute: 720, percent: 0 }], 720), 0, "exact second point");
eq(interpolatePercent([{ minute: 0, percent: 100 }, { minute: 720, percent: 0 }], 1439), 100, "wrap segment near end of day");

// wrap-around over midnight: 23:00=100 and 01:00=0 -> 00:00=50
eq(interpolatePercent([{ minute: 1380, percent: 100 }, { minute: 60, percent: 0 }], 0), 50, "wrap-around midnight midpoint");
eq(interpolatePercent([{ minute: 1380, percent: 100 }, { minute: 60, percent: 0 }], 1380), 100, "wrap segment start");
eq(interpolatePercent([{ minute: 1380, percent: 100 }, { minute: 60, percent: 0 }], 60), 0, "wrap segment end");
eq(interpolatePercent([{ minute: 1380, percent: 100 }, { minute: 60, percent: 0 }], 1439), 51, "wrap segment near end of day");

// minute-exact edges, unsorted input is sorted first
eq(interpolatePercent([{ minute: 100, percent: 20 }, { minute: 0, percent: 80 }], 50), 50, "unsorted input, midpoint");

// x mapping (viewBox width 1440 -> 1 unit = 1 minute)
eq(minuteToX(0, 1440), 0, "minuteToX 0");
eq(minuteToX(720, 1440), 720, "minuteToX 720");
eq(minuteToX(1439, 1440), 1439, "minuteToX 1439");
eq(snapMinute(720, 1440), 720, "snapMinute exact");
eq(snapMinute(719.6, 1440), 720, "snapMinute rounds");
eq(snapMinute(-5, 1440), 0, "snapMinute clamps low");
eq(snapMinute(2000, 1440), 1439, "snapMinute clamps high");
eq(xToMinute(360, 720), 720, "xToMinute with half width");

// y mapping (height 100, 0 at top): percent 100 -> y 0, percent 0 -> y 100
eq(percentToY(100, 100), 0, "percentToY 100 -> top");
eq(percentToY(0, 100), 100, "percentToY 0 -> bottom");
eq(percentToY(50, 100), 50, "percentToY 50 -> middle");
eq(yToPercent(0, 100), 100, "yToPercent top -> 100");
eq(yToPercent(100, 100), 0, "yToPercent bottom -> 0");
eq(yToPercent(25, 100), 75, "yToPercent 25 -> 75");
eq(yToPercent(-10, 100), 100, "yToPercent clamps high");
eq(yToPercent(110, 100), 0, "yToPercent clamps low");

// sortPoints does not mutate the input
const input = [{ minute: 100, percent: 1 }, { minute: 5, percent: 2 }];
const sorted = sortPoints(input);
eq(sorted.map((p) => p.minute), [5, 100], "sortPoints sorts by minute");
eq(input.map((p) => p.minute), [100, 5], "sortPoints leaves input untouched");

// validatePoints: unique minutes, ranges
assert(validatePoints([{ minute: 0, percent: 0 }, { minute: 1439, percent: 100 }]), "valid edges");
assert(!validatePoints([{ minute: 0, percent: 0 }, { minute: 0, percent: 5 }]), "duplicate minute invalid");
assert(!validatePoints([{ minute: 1440, percent: 5 }]), "minute 1440 invalid");
assert(!validatePoints([{ minute: -1, percent: 5 }]), "minute -1 invalid");
assert(!validatePoints([{ minute: 5, percent: 101 }]), "percent 101 invalid");
assert(!validatePoints([{ minute: 5, percent: -1 }]), "percent -1 invalid");
assert(!validatePoints([{ minute: 5.5, percent: 5 }]), "non-integer minute invalid");
assert(validatePoints([]), "empty valid");

if (failures > 0) {
  console.error(`${failures} volume schedule check(s) failed`);
  process.exit(1);
}
console.log("volume_schedule_unit_check: all checks passed");
