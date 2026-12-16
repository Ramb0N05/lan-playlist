// D-575: coverage of a waveform recording - pure logic, node-testable like lib/progress.ts.
// Coverage = present blocks / expected blocks in percent (0..100). The expected block count
// is the 100 ms raster of the song: ceil(duration_ms / 100) (= CardWaveform.totalBlocks);
// present = number of non-null values (or the live waveform_blocks_collected of the current
// song). 100 only when present >= expected, so 99.x% still displays as 99.

export const COVERAGE_BLOCK_MS = 100;

// expected block count of a song (the raster size ceil(duration_ms / 100), at least 1)
export function expectedBlockCount(durationMs: number): number {
  const d = Number.isFinite(durationMs) ? Math.max(0, durationMs) : 0;
  return Math.max(1, Math.ceil(d / COVERAGE_BLOCK_MS));
}

// number of non-null entries in a sparse value list
export function countPresentBlocks(values: readonly (unknown | null)[] | null | undefined): number {
  if (!values) return 0;
  let n = 0;
  for (const v of values) if (v !== null && v !== undefined) n++;
  return n;
}

// coverage in percent 0..100; 100 only when present >= expected (never rounded up to 100)
export function coveragePercent(presentBlocks: number, expectedBlocks: number): number {
  if (!Number.isFinite(expectedBlocks) || expectedBlocks <= 0) return 0;
  const present = Number.isFinite(presentBlocks) ? Math.max(0, presentBlocks) : 0;
  if (present >= expectedBlocks) return 100;
  return Math.floor((present / expectedBlocks) * 100);
}
