// D-575/D-579: unit check of the coverage logic (frontend/src/lib/coverage.ts) - run with
// plain Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests CI job.
// Covers: expected block raster ceil(duration_ms/100) (min 1), present = non-null count of
// the effectively stored wave, coverage 0..100 with 100 only at present >= expected (99.9%
// still shows 99), clamps. D-579: cardCoverage counts stable across plays (no restart at 0
// per play, no drop after a near-100% play) - the play frontier is not an input.
import { expectedBlockCount, countPresentBlocks, coveragePercent, cardCoverage, missingBlocks, COVERAGE_BLOCK_MS } from "../src/lib/coverage.ts";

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

// D-575/D-579 card computation (cardCoverage) - shared by PublicHome, UserView, SongDetailDialog
const wave300of600 = new Array(600).fill(null).map((v, i) => (i < 300 ? [1, 1] : v));
const wave1990of2000 = new Array(2000).fill(null).map((v, i) => (i < 1990 ? [1, 1] : v));

// values fallback: not current -> present = non-null values; 300/600 -> 50, not done
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: false }),
  { coverage: 50, done: false, invalidated: false, pulsing: false },
  "card: 300/600 values, not current -> 50, not done",
);

// totalBlocks fallback: totalBlocks null -> expectedBlockCount(durationMs)
eq(
  cardCoverage({ totalBlocks: null, durationMs: 60000, values: wave300of600, isCurrent: false }).coverage,
  50,
  "card: totalBlocks null -> expectedBlockCount(durationMs)",
);

// D-579: present is ALWAYS counted from the effectively stored wave (values) - the play
// frontier (waveform_blocks_collected) is never an input. A current song with 1990/2000
// stored blocks shows 99 while recording (values carry the live override), not the
// frontier of the current play
eq(
  cardCoverage({ totalBlocks: 2000, durationMs: 200000, values: wave1990of2000, isCurrent: true, recordMode: "full_revalidation" }),
  { coverage: 99, done: false, invalidated: false, pulsing: true },
  "D-579 card: current song 1990/2000 stored -> 99 (not the play frontier), pulsing in full_revalidation",
);

// D-579: the count is stable across plays - the SAME stored wave after the play ended
// (session gone, song no longer current) still shows 99, no drop back to a low value
eq(
  cardCoverage({ totalBlocks: 2000, durationMs: 200000, values: wave1990of2000, isCurrent: false, recordMode: null }),
  { coverage: 99, done: false, invalidated: false, pulsing: false },
  "D-579 card: after play end the same stored wave still shows 99 (no drop)",
);

// D-579: no restart at 0 per play - a fresh play of an already 99%-stored song counts the
// stored blocks, not the new play's frontier (values are the effective stored wave)
eq(
  cardCoverage({ totalBlocks: 2000, durationMs: 200000, values: wave1990of2000, isCurrent: true, recordMode: "initial" }).coverage,
  99,
  "D-579 card: new play of a 99%-stored song does not restart at 0",
);

// a current song with a still-empty wave (fresh recording, nothing stored yet) -> 0
eq(
  cardCoverage({ totalBlocks: 2000, durationMs: 200000, values: null, isCurrent: true, recordMode: "initial" }),
  { coverage: 0, done: false, invalidated: false, pulsing: true },
  "D-579 card: current song without stored blocks yet -> 0, pulsing in initial",
);

// completes fallback: coverage < 100 but completes[track] -> done, no pulse even in initial mode
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: wave300of600, isCurrent: true, complete: true, recordMode: "initial" }),
  { coverage: 50, done: true, invalidated: false, pulsing: false },
  "card: completes fallback -> done, no pulse",
);

// full coverage -> done via coverage >= 100
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: new Array(600).fill([1, 1]), isCurrent: false }),
  { coverage: 100, done: true, invalidated: false, pulsing: false },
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

// D-584: missingBlocks - expected minus present, clamped at 0; expected falls back to the
// value list length when no totalBlocks is given (api mode)
{
  const wave = [1, null, 2, null, 3]; // 3 present of 5
  eq(missingBlocks(10, wave), 7, "D-584: 10 expected, 3 present -> 7 missing");
  eq(missingBlocks(3, wave), 0, "D-584: 3 expected, 3 present -> 0 missing");
  eq(missingBlocks(2, wave), 0, "D-584: clamped at 0 (more present than expected)");
  eq(missingBlocks(null, wave), 2, "D-584: no totalBlocks -> expected = values.length (5) -> 2 missing");
  eq(missingBlocks(undefined, null), 0, "D-584: no values, no expected -> 0");
  eq(missingBlocks(100, null), 100, "D-584: no values at all -> all expected blocks missing");
  eq(missingBlocks(0, wave), 2, "D-584: expected 0 is not a valid raster -> falls back to values.length");
}

// B2: while a recording is ACTIVE, coverage follows the play frontier
// (blocksCollected / totalBlocks), not the present count of the (possibly still empty) wave
{
  const emptyLive = [null, null, null, null];
  // recording active, 250 of 600 blocks collected, live wave still empty -> 41%
  eq(
    cardCoverage({ totalBlocks: 600, durationMs: 60000, values: emptyLive, isCurrent: true, recordMode: "initial", recordingActive: true, blocksCollected: 250 }).coverage,
    41,
    "B2: recordingActive -> coverage from blocksCollected (250/600 -> 41), not from empty live values",
  );
  // not recording -> present count of the values is used (blocksCollected ignored)
  eq(
    cardCoverage({ totalBlocks: 600, durationMs: 60000, values: emptyLive, isCurrent: true, recordMode: null, recordingActive: false, blocksCollected: 250 }).coverage,
    0,
    "B2: not recording -> coverage from values, blocksCollected ignored",
  );
  // recording active but no frontier yet -> 0
  eq(
    cardCoverage({ totalBlocks: 600, durationMs: 60000, values: null, isCurrent: true, recordMode: "initial", recordingActive: true, blocksCollected: 0 }).coverage,
    0,
    "B2: recordingActive with frontier 0 -> 0%",
  );
  // full frontier -> 100 even with an empty live wave
  eq(
    cardCoverage({ totalBlocks: 600, durationMs: 60000, values: null, isCurrent: true, recordMode: "initial", recordingActive: true, blocksCollected: 600 }).coverage,
    100,
    "B2: frontier == totalBlocks -> 100%",
  );
}

// D-623: invalidated marker - only effective at done (100% coverage or complete flag);
// below 100% the plain percentage stays and invalidated is false
const fullWave = Array.from({ length: 600 }, () => [0.5, 0.5]);
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: fullWave, isCurrent: false, invalidated: true }),
  { coverage: 100, done: true, invalidated: true, pulsing: false },
  "D-623: invalidated + 100% -> done && invalidated (amber ! branch)",
);
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: fullWave, isCurrent: false, complete: true, invalidated: true }).invalidated,
  true,
  "D-623: complete flag + invalidated -> invalidated true (done via complete)",
);
const halfWave = fullWave.slice(0, 300);
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: halfWave, isCurrent: false, invalidated: true }),
  { coverage: 50, done: false, invalidated: false, pulsing: false },
  "D-623: invalidated below 100% -> stays percentage, invalidated false",
);
eq(
  cardCoverage({ totalBlocks: 600, durationMs: 60000, values: fullWave, isCurrent: false, invalidated: false }).invalidated,
  false,
  "D-623: not invalidated -> check mark path",
);

if (failures > 0) {
  console.error(`${failures} coverage_unit_check assertion(s) failed`);
  process.exit(1);
}
console.log("coverage_unit_check: all assertions passed");
