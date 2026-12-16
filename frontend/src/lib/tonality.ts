// D-515/D-528: tonality (Spotify audio-features key/mode) as a Camelot badge.
// key 0-11 (C..B), mode 1 = Dur (B), 0 = Moll (A) - standard Camelot wheel:
// C-Dur = 8B, A-Moll = 8A (relative pair -> same number), E-Dur = 12B, F#-Moll = 11A,
// E-Moll = 9A, G-Dur = 9B, Ab-Moll = 1A. Verified against the public wheel charts of
// Mixed In Key (mixedinkey.com/camelot-wheel) and DJ.Studio (dj.studio/blog/camelot-wheel).
// Each of the 24 Camelot positions gets its own fixed color (deterministic table).
// D-537 (aendert D-528): the 24 values are the palette colors of the user's Camelot
// wheel chart, measured directly left of the right frame line of each tonality
// rectangle (all 96 consistency checks uniform), in order 1A, 1B, 2A, 2B, ..., 12A, 12B.

export interface Tonality {
  key: number; // 0-11
  mode: number; // 0 = Moll, 1 = Dur
}

const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

// Camelot wheel number per key (index C..B): major (B) and minor (A); relative
// Dur/Moll pairs (key i major, key (i+9)%12 minor) share the same number
const MAJOR_NUM = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1];
const MINOR_NUM = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10];

// fixed 24-color table (D-537: chart colors directly left of the right frame line of
// each tonality rectangle), index = (number - 1) * 2 + (mode === 1 ? 1 : 0)
export const CAMELOT_COLORS = [
  "#6ef4e0", "#0fedcb", // 1A / 1B
  "#8af5b2", "#43ef84", // 2
  "#b9f898", "#89f251", // 3
  "#ffe093", "#ffcd4e", // 4
  "#ffc5af", "#ffa27e", // 5
  "#ffbbc2", "#ff8b97", // 6
  "#ffb0d0", "#ff86b7", // 7
  "#f5b3e8", "#ef88dc", // 8
  "#e2bdff", "#cf93ff", // 9
  "#c1d1ff", "#a4bbff", // 10
  "#99e8fc", "#5bdafa", // 11
  "#6ef4f4", "#0fedec", // 12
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
