// D-526/D-542: device-pixel waveform layout. The old viewBox-unit gap (WAVEFORM_BAR_GAP =
// 0.08 viewBox units) scaled with card width / block count, so the on-screen gap varied
// per song and window size and rastered differently at fractional pitch (periodic
// moire). The layout is computed in DEVICE pixels: the container's CSS width times
// the devicePixelRatio is the integer device-pixel width W_dev and every column boundary
// is an integer device pixel. D-542 (aendert D-526): bars are GAP-FREE - column c spans
// [x_c, x_{c+1}) (width = x_{c+1} - x_c device pixels), so adjacent bars touch exactly;
// a visible gap appears ONLY where blocks are missing (null columns, D-481 preserved).
//
// Aggregation: p = W_dev / n device pixels per block. When p < 2 the blocks are finer
// than two device pixels, so k = ceil(2 / p) blocks are aggregated into one column
// (k = 1 when p >= 2); m = ceil(n / k) columns; column pitch q = W_dev / m >= 2 device
// pixels. Column c has integer boundaries x_c = round(c * W_dev / m); its bar spans
// [x_c, x_{c+1}) (width >= 1 device pixel, no gap behind). The value per channel half of
// a column is the MAXIMUM over the covered blocks [c*k, (c+1)*k); a column whose covered
// blocks are all null renders nothing (D-481 preserved).

export interface WaveformColumn {
  x: number; // integer device-pixel start of the bar
  width: number; // bar width in device pixels, >= 1; bar spans [x, x + width), gap-free (D-542)
  blockStart: number; // first covered block index [blockStart, blockEnd)
  blockEnd: number; // one past the last covered block index
  value: [number, number] | null; // max per channel half; null = no column rendered
}

export interface WaveformLayout {
  viewBoxWidth: number; // W_dev device pixels - the svg viewBox is "0 0 W_dev 100"
  columns: WaveformColumn[]; // only renderable columns (non-null value)
}

export function computeWaveformLayout(
  containerCssWidth: number,
  dpr: number,
  values: readonly (readonly [number, number] | null)[],
  totalBlocks?: number,
): WaveformLayout {
  const cssW = Number.isFinite(containerCssWidth) ? Math.max(0, containerCssWidth) : 0;
  const ratio = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
  const W = Math.max(1, Math.floor(cssW * ratio)); // device-pixel width of the container
  // D-533: the grid is the TOTAL block count of the song (ceil(duration_ms / 100)), not
  // values.length - block index i always lands in grid slot [i, totalBlocks), so every bar
  // has a fixed position at a constant card width and a growing recording builds up
  // strictly from left to right instead of spreading over the full card width
  const grid = Number.isFinite(totalBlocks) && (totalBlocks as number) > 0 ? Math.floor(totalBlocks as number) : values.length;
  const n = Math.max(values.length, grid);
  if (n === 0) return { viewBoxWidth: W, columns: [] };
  const p = W / n; // device pixels per block
  const k = Math.max(1, Math.ceil(2 / p)); // aggregation factor (>= 2 device px per column)
  const m = Math.ceil(n / k); // column count; pitch q = W / m >= 2
  const columns: WaveformColumn[] = [];
  for (let c = 0; c < m; c++) {
    const x0 = Math.round((c * W) / m); // integer device-pixel column boundary
    const x1 = Math.round(((c + 1) * W) / m);
    const width = x1 - x0; // D-542: bar spans [x0, x1) - gap-free, the next bar starts at x1
    if (width < 1) continue; // cannot happen for q >= 2, kept as a guard
    const blockStart = c * k;
    const blockEnd = Math.min(n, (c + 1) * k);
    let l = -Infinity;
    let r = -Infinity;
    let any = false;
    for (let b = blockStart; b < blockEnd; b++) {
      const v = values[b];
      if (v === null || v === undefined) continue; // D-481: null block contributes nothing
      any = true;
      if (v[0] > l) l = v[0];
      if (v[1] > r) r = v[1];
    }
    if (!any) continue; // all covered blocks null -> no column (D-481)
    columns.push({ x: x0, width, blockStart, blockEnd, value: [l, r] });
  }
  return { viewBoxWidth: W, columns };
}
