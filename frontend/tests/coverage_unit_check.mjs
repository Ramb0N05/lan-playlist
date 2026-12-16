// D-575: unit check of the coverage logic (frontend/src/lib/coverage.ts) - run with plain
// Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests CI job.
// Covers: expected block raster ceil(duration_ms/100) (min 1), present = non-null count,
// coverage 0..100 with 100 only at present >= expected (99.9% still shows 99), clamps.
import { expectedBlockCount, countPresentBlocks, coveragePercent, cardCoverage, COVERAGE_BLOCK_MS } from "../src/lib/coverage.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

eq(COVERAGE_BLOCK_MS, 100, "coverage grid is 100 ms");

// expected raster: ceil(duration_ms / 100), at least 1
eq(expectedBlockCount(180000), 1800, "180 s -> 1800 blocks");
eq(expectedBlockCount(10000), 100, "10 s -> 100 blocks");
eq(expectedBlockCount(10050), 101, "ceil: 10.05 s -> 101 blocks");
eq(expectedBlockCount(0), 1, "0 ms -> 1 (min)");
eq(expectedBlockCount(-5), 1, "negative clamped -> 1");

// present = non-null entries
const sparse = [null, [1, 2], null, [3, 4], null, null];
eq(countPresentBlocks(sparse), 2, "non-null count");
eq(countPresentBlocks([]), 0, "empty -> 0");
eq(countPresentBlocks(null), 0, "null -> 0");
eq(countPresentBlocks(undefined), 0, "undefined -> 0");

// coverage percent: 0..100, 100 only when present >= expected
eq(coveragePercent(0, 100), 0, "0%");
eq(coveragePercent(50, 100), 50, "50%");
eq(coveragePercent(99, 100), 99, "99%");
eq(coveragePercent(100, 100), 100, "100% at full coverage");
eq(coveragePercent(150, 100), 100, "over-collected clamped to 100");
eq(coveragePercent(199, 200), 99, "99.5% floors to 99 (never rounds up to 100)");
eq(coveragePercent(5, 0), 0, "expected 0 -> 0");
eq(coveragePercent(5, -3), 0, "negative expected -> 0");
eq(coveragePercent(-1, 100), 0, "negative present clamped to 0");

// end-to-end shape: 300 of 600 blocks present on a 60 s song -> 50
eq(coveragePercent(countPresentBlocks(new Array(600).fill(null).map((v, i) => (i < 300 ? [1, 1] : v))), expectedBlockCount(60000)), 50, "300/600 blocks of 60 s -> 50");

// D-575 card computation (cardCoverage) - shared by PublicHome, UserView, SongDetailDialog
const wave300of600 = new Array(600).fill(null).map((v, i) => (i < 300 ? [1, 1] : v));

// values fallback: not current -> present = non-null values; 300/600 -> 50, not done
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: false }),
  { coverage: 50, done: false, pulsing: false },
  "card: 300/600 values, not current -> 50, not done",
);

// totalBlocks fallback: totalBlocks null -> expectedBlockCount(durationMs)
eq(
  cardCoverage({ totalBlocks: null, durationMs: 60000, values: wave300of600, isCurrent: false }).coverage,
  50,
  "card: totalBlocks null -> expectedBlockCount(durationMs)",
);

// live override: current song with waveform_blocks_collected wins over the wave values
// (130/2000 = 6), pulsing in record mode initial, not done
eq(
  cardCoverage({ totalBlocks: 2000, durationMs: 200000, values: wave300of600, isCurrent: true, liveCollected: 130, recordMode: "initial" }),
  { coverage: 6, done: false, pulsing: true },
  "card: live override 130/2000 -> 6, pulsing in initial",
);

// live override not used for non-current songs (liveCollected ignored)
eq(
  cardCoverage({ totalBlocks: 2000, durationMs: 200000, values: wave300of600, isCurrent: false, liveCollected: 130 }).coverage,
  15,
  "card: liveCollected ignored when not current (300/2000 -> 15)",
);

// completes fallback: coverage < 100 but completes[track] -> done, no pulse even in initial mode
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: true, liveCollected: 300, complete: true, recordMode: "initial" }),
  { coverage: 50, done: true, pulsing: false },
  "card: completes fallback -> done, no pulse",
);

// full coverage -> done via coverage >= 100
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: new Array(600).fill([1, 1]), isCurrent: false }),
  { coverage: 100, done: true, pulsing: false },
  "card: 600/600 -> 100, done",
);

// pulsing only in active record modes and only for the current song
for (const mode of ["partial_refetch", "full_revalidation"]) {
  eq(
    cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: true, recordMode: mode }).pulsing,
    true,
    `card: pulsing in mode ${mode}`,
  );
}
eq(cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: true, recordMode: null }).pulsing, false, "card: no pulse without record mode");
eq(cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: false, recordMode: "initial" }).pulsing, false, "card: no pulse when not current");

if (failures > 0) {
  console.error(`${failures} coverage_unit_check assertion(s) failed`);
  process.exit(1);
}
console.log("coverage_unit_check: all assertions passed");
