// D-626: pure trigger logic for the laser-engraver playhead animation (WP-5) -
// node-testable like lib/playhead.ts, see frontend/tests/playhead_engrave_unit_check.mjs.
// The animation fires only while the current song records ("growing") in mode
// "initial" (all new live blocks count) or "full_revalidation" (only blocks within
// +/- ENGRAVE_WINDOW_BLOCKS = +/-10 blocks = +/-1 s of the playhead, ENG-1) - never in
// "partial_refetch". It starts only at >= ENGRAVE_MIN_RUN = 3 ADJACENT new blocks (ENG-2).
// endBlock is the max eligible block index (monotone via the hook's ref).

export const ENGRAVE_WINDOW_BLOCKS = 10; // ENG-1: +/-1 s at the 100 ms raster
export const ENGRAVE_MIN_RUN = 3; // ENG-2: start only at 3 adjacent new blocks

export interface EngraveInput {
  recordMode: string | null; // waveform_record_mode: initial | full_revalidation | partial_refetch | null
  liveBlockIndices: readonly number[]; // block indices present in waveform_live
  playheadBlock: number; // floor(progressMs / 100)
  recordingStatus: string | null; // waveform_recording_status: growing | complete | partial | invalidated | null
}

export interface EngraveResult {
  active: boolean; // animation visible (fade handled by the component via paused)
  endBlock: number; // max eligible block index (-1 when none)
}

// overlay state consumed by components/PlayheadEngrave.tsx (via hooks/playheadEngrave.ts)
export interface PlayheadEngraveState {
  active: boolean;
  paused: boolean;
  percent: number; // playhead position in % of the song
  widthPercent: number; // overlay width in % of the song (playhead -> last new block)
}

// longest run of consecutive indices in a sorted list of eligible blocks
function longestRun(indices: number[]): number {
  let best = 0;
  let run = 0;
  let prev = NaN;
  for (const idx of indices) {
    run = idx === prev + 1 ? run + 1 : 1;
    if (run > best) best = run;
    prev = idx;
  }
  return best;
}

export function engraveBlocks(input: EngraveInput): EngraveResult {
  if (input.recordingStatus !== "growing") return { active: false, endBlock: -1 };
  if (input.recordMode !== "initial" && input.recordMode !== "full_revalidation") {
    return { active: false, endBlock: -1 }; // never in partial_refetch / null
  }
  const eligible = input.liveBlockIndices
    .filter((i) => Number.isFinite(i) && i >= 0)
    .filter((i) => input.recordMode === "initial" || Math.abs(i - input.playheadBlock) <= ENGRAVE_WINDOW_BLOCKS)
    .sort((a, b) => a - b);
  if (eligible.length === 0) return { active: false, endBlock: -1 };
  const endBlock = eligible[eligible.length - 1];
  const active = longestRun(eligible) >= ENGRAVE_MIN_RUN;
  return { active, endBlock };
}
