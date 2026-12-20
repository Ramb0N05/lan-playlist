// B1: pure waveform display normalization (node-testable like lib/coverage.ts) -
// moved out of hooks/waveforms.ts so the plain-Node unit checks can import it.
// D-484/D-491/D-504: normalize per channel to 0..255 over the ENTIRE present value
// list (old + newly added values together) and upmix api-mode mono buckets to [v, v].
// The scaling is deterministic: if the channel maximum is unchanged, no displayed bar
// value changes. null gaps (D-481) stay null. B1: live recording values use the SAME
// max normalization - pure display scaling; the persisted raw RMS values (0..1) stay
// unchanged in the DB.

export type WavePair = [number, number];
// api mode: plain 0..255 bucket; daemon mode: [l, r] RMS pair 0..1; null = gap (D-481)
export type RawWaveValue = number | WavePair | null;

function normalizeChannel(values: (number | null)[]): (number | null)[] {
  // D-473: scale raw values against the channel maximum to 0..255 (api-mode buckets are
  // already 0..255). D-481: null stays null. max <= 0 (silence) -> all present values 0
  const max = values.reduce<number>((m, v) => Math.max(m, v ?? 0), 0);
  if (max <= 0) return values.map((v) => (v === null ? null : 0));
  return values.map((v) => (v === null ? null : Math.round((v / max) * 255)));
}

export function normalizeWaveValues(values: RawWaveValue[]): (WavePair | null)[] {
  const l = normalizeChannel(values.map((v) => (Array.isArray(v) ? v[0] : v)));
  const r = normalizeChannel(values.map((v) => (Array.isArray(v) ? v[1] : v)));
  return values.map((_, i) => (l[i] === null ? null : [l[i] as number, r[i] as number]));
}
