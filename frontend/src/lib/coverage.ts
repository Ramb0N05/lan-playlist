// D-575/D-579: coverage of a waveform recording - pure logic, node-testable like
// lib/progress.ts. Coverage = present blocks / expected blocks in percent (0..100). The
// expected block count is the 100 ms raster of the song: ceil(duration_ms / 100)
// (= CardWaveform.totalBlocks); present = number of non-null values of the EFFECTIVELY
// STORED wave. D-579: present is always counted from the wave values (the live override
// current.waveform_live for the current song, the stored wave otherwise) - never from the
// play frontier waveform_blocks_collected, which restarts at 0 with every play and drops when
// the session ends; the frontier stays reserved for the waveform floor (waveformFloorMs,
// D-498/D-503/D-525). 100 only when present >= expected, so 99.x% still displays as 99.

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

// D-584: number of blocks still missing for a full raster - expected minus present,
// clamped at 0. expected falls back to the value list length (api mode has no totalBlocks)
export function missingBlocks(expectedBlocks: number | null | undefined, values: readonly (unknown | null)[] | null | undefined): number {
  const expected = Number.isFinite(expectedBlocks as number) && (expectedBlocks as number) > 0 ? Math.floor(expectedBlocks as number) : values ? values.length : 0;
  return Math.max(0, expected - countPresentBlocks(values));
}

// D-575/D-579: per-card coverage computation shared by PublicHome, UserView and
// SongDetailDialog. expected = wf.totalBlocks (daemon raster) or the fallback
// expectedBlockCount(duration_ms); present = the non-null values of the effectively stored
// wave (values already carries the live override current.waveform_live for the current
// song - D-579: never the play frontier waveform_blocks_collected); done = 100% or a
// completed recording (completes map); pulsing = the current song records in an active
// mode and is not done
export interface CardCoverageInput {
  totalBlocks?: number | null;
  durationMs: number;
  values?: readonly (unknown | null)[] | null;
  isCurrent: boolean;
  complete?: boolean; // completes[track] fallback
  invalidated?: boolean; // D-623: recording row invalidated (re-record pending) - only effective at 100% coverage
  recordMode?: string | null; // waveform_record_mode of the current song
  recordingActive?: boolean; // B2: an active recording of the current song (status "growing")
  blocksCollected?: number | null; // B2: play frontier waveform_blocks_collected (recording progress while recordingActive)
}

export interface CardCoverage {
  coverage: number; // 0..100
  done: boolean; // 100% or completed -> check mark, emerald, no pulse
  invalidated: boolean; // D-623: done && invalidated -> amber "!" instead of the check mark
  pulsing: boolean; // active recording of the current song, not done
}

export function cardCoverage(input: CardCoverageInput): CardCoverage {
  const expected = input.totalBlocks ?? expectedBlockCount(input.durationMs);
  // D-579: present is counted from the effectively stored wave (input.values) - for the
  // current song that is the live override (current.waveform_live), for all others the
  // stored wave. B2 exception: while a recording is ACTIVE, the progress comes from the
  // play frontier waveform_blocks_collected (blocks_collected / totalBlocks), because the
  // live map can still be empty when no confirmed block has arrived yet
  const present =
    input.recordingActive && input.blocksCollected != null ? input.blocksCollected : countPresentBlocks(input.values);
  const coverage = coveragePercent(present, expected);
  const done = coverage >= 100 || input.complete === true;
  // D-623: the invalidated marker only shows at 100% coverage (done) - below 100%
  // the plain percentage stays
  const invalidated = done && input.invalidated === true;
  const pulsing =
    input.isCurrent &&
    !done &&
    (input.recordMode === "initial" || input.recordMode === "partial_refetch" || input.recordMode === "full_revalidation");
  return { coverage, done, invalidated, pulsing };
}
