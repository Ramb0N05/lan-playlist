// D-628: targeted waveform invalidation on song change - matches only the
// ["waveforms", ...ids] batches that contain the given track id, so a song change
// refetches the previous song's batch (finalized wave) but not every batch
export function waveformBatchPredicate(trackId: string) {
  return (query: { queryKey: readonly unknown[] }): boolean =>
    (query.queryKey.slice(1) as string[]).includes(trackId);
}
