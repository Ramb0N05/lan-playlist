// W1: batched waveform loading - the daemon-mode waveform endpoint returns the raw
// 100 ms [l, r] blocks per track (several MB for many queue songs in one response),
// so the frontend loads it in small batches instead of one big request.
// Pure helpers (no React, no fetch) so they run in the plain-Node unit checks:
// planWaveformBatches splits the ids into batches of WAVEFORM_BATCH_SIZE with the
// current song first, computeBatchEnablement caps the parallel in-flight batches at
// WAVEFORM_MAX_PARALLEL (FIFO), and runWaveformBatchQueue is the promise-pool worker
// queue used when batches are fired manually (a failing batch never stops the chain).

export const WAVEFORM_BATCH_SIZE = 3;
export const WAVEFORM_MAX_PARALLEL = 3;

// Split ids into batches of WAVEFORM_BATCH_SIZE. The current song goes first (its
// card should render its wave before the rest), then the remaining ids in the given
// (queue) order; duplicates and nullish entries are dropped.
export function planWaveformBatches(ids: (string | null | undefined)[], currentId?: string | null): string[][] {
  const seen = new Set<string>();
  const ordered: string[] = [];
  if (currentId && ids.includes(currentId)) {
    ordered.push(currentId);
    seen.add(currentId);
  }
  for (const id of ids) {
    if (id && !seen.has(id)) {
      seen.add(id);
      ordered.push(id);
    }
  }
  const batches: string[][] = [];
  for (let i = 0; i < ordered.length; i += WAVEFORM_BATCH_SIZE) {
    batches.push(ordered.slice(i, i + WAVEFORM_BATCH_SIZE));
  }
  return batches;
}

// Decide per batch whether it may start fetching now. `states[i].fresh` means the
// batch's data is already in the cache and not stale (no fetch needed, consumes no
// budget); otherwise the batch needs a fetch and consumes one slot of the parallel
// budget, in array (FIFO) order. Batches already in flight have fresh = false and
// keep their slot, so at most maxParallel batches are ever enabled/fetching.
export function computeBatchEnablement(states: { fresh: boolean }[], maxParallel: number = WAVEFORM_MAX_PARALLEL): boolean[] {
  let budget = maxParallel;
  return states.map((s) => {
    if (s.fresh) return false;
    if (budget <= 0) return false;
    budget -= 1;
    return true;
  });
}

export interface BatchSettled<T> {
  batch: string[];
  result: T | null;
  error: unknown;
}

// FIFO worker pool: at most maxParallel batches run worker() concurrently; a batch
// whose worker rejects is reported via onSettled with error set and never stops the
// queue. Resolves when every batch has settled.
export async function runWaveformBatchQueue<T>(
  batches: string[][],
  worker: (batch: string[]) => Promise<T>,
  opts: { maxParallel?: number; onSettled?: (s: BatchSettled<T>) => void } = {},
): Promise<void> {
  const maxParallel = Math.max(1, opts.maxParallel ?? WAVEFORM_MAX_PARALLEL);
  let next = 0;
  const loop = async (): Promise<void> => {
    while (next < batches.length) {
      const batch = batches[next];
      next += 1;
      try {
        const result = await worker(batch);
        opts.onSettled?.({ batch, result, error: null });
      } catch (error) {
        opts.onSettled?.({ batch, result: null, error });
      }
    }
  };
  const workers = Array.from({ length: Math.min(maxParallel, batches.length) }, () => loop());
  await Promise.all(workers);
}
