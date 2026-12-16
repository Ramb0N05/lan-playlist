// D-515/D-528: tonality (Spotify audio-features key/mode) as a Camelot badge.
// key 0-11 (C..B), mode 1 = Dur (B), 0 = Moll (A) - standard Camelot wheel:
// C-Dur = 8B, A-Moll = 8A (relative pair -> same number), E-Dur = 12B, F#-Moll = 11A,
// E-Moll = 9A, G-Dur = 9B, Ab-Moll = 1A. Verified against the public wheel charts of
// Mixed In Key (mixedinkey.com/camelot-wheel) and DJ.Studio (dj.studio/blog/camelot-wheel).
// Each of the 24 Camelot positions gets its own fixed color (deterministic table).

export interface Tonality {
  key: number; // 0-11
  mode: number; // 0 = Moll, 1 = Dur
}

const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

// Camelot wheel number per key (index C..B): major (B) and minor (A); relative
// Dur/Moll pairs (key i major, key (i+9)%12 minor) share the same number
const MAJOR_NUM = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1];
const MINOR_NUM = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10];

// fixed 24-color table, index = (number - 1) * 2 + (mode === 1 ? 1 : 0)
export const CAMELOT_COLORS = [
  "#f87171", "#ef4444", // 1A / 1B
  "#fb923c", "#f97316", // 2
  "#fbbf24", "#f59e0b", // 3
  "#a3e635", "#84cc16", // 4
  "#4ade80", "#22c55e", // 5
  "#2dd4bf", "#14b8a6", // 6
  "#22d3ee", "#06b6d4", // 7
  "#818cf8", "#6366f1", // 8
  "#a78bfa", "#8b5cf6", // 9
  "#e879f9", "#d946ef", // 10
  "#f472b6", "#ec4899", // 11
  "#fca5a5", "#dc2626", // 12
];

export function camelotCode(t: Tonality): string {
  const num = t.mode === 1 ? MAJOR_NUM[t.key] : MINOR_NUM[t.key];
  return `${num}${t.mode === 1 ? "B" : "A"}`;
}

export function camelotColor(t: Tonality): string {
  const num = t.mode === 1 ? MAJOR_NUM[t.key] : MINOR_NUM[t.key];
  return CAMELOT_COLORS[(num - 1) * 2 + (t.mode === 1 ? 1 : 0)];
}

// classic notation for the title attribute, e.g. "C-Dur" / "A-Moll"
export function tonalityTitle(t: Tonality): string {
  return `${NOTE_NAMES[t.key]}-${t.mode === 1 ? "Dur" : "Moll"}`;
}
