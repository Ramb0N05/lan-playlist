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

// D-575: per-card coverage computation shared by PublicHome, UserView and
// SongDetailDialog. expected = wf.totalBlocks (daemon raster) or the fallback
// expectedBlockCount(duration_ms); present = the live waveform_blocks_collected of the
// current song when available, else the non-null values of the wave; done = 100% or a
// completed recording (completes map); pulsing = the current song records in an active
// mode and is not done
export interface CardCoverageInput {
  totalBlocks?: number | null;
  durationMs: number;
  values?: readonly (unknown | null)[] | null;
  isCurrent: boolean;
  liveCollected?: number | null; // waveform_blocks_collected of the current song
  complete?: boolean; // completes[track] fallback
  recordMode?: string | null; // waveform_record_mode of the current song
}

export interface CardCoverage {
  coverage: number; // 0..100
  done: boolean; // 100% or completed -> check mark, emerald, no pulse
  pulsing: boolean; // active recording of the current song, not done
}

export function cardCoverage(input: CardCoverageInput): CardCoverage {
  const expected = input.totalBlocks ?? expectedBlockCount(input.durationMs);
  const present = input.isCurrent && input.liveCollected != null ? input.liveCollected : countPresentBlocks(input.values);
  const coverage = coveragePercent(present, expected);
  const done = coverage >= 100 || input.complete === true;
  const pulsing =
    input.isCurrent &&
    !done &&
    (input.recordMode === "initial" || input.recordMode === "partial_refetch" || input.recordMode === "full_revalidation");
  return { coverage, done, pulsing };
}
