// D-528/D-537: unit check of the Camelot mapping (frontend/src/lib/tonality.ts) - run with
// plain Node (type stripping), wired into ui_dom_check.py so it runs in the ui-tests CI job.
// Standard wheel (verified against mixedinkey.com and dj.studio camelot wheel charts):
// all 24 codes correct, every relative Dur/Moll pair shares the same number.
// D-537: the 24 colors are asserted as exact expected values (chart palette colors
// directly left of the right frame line of each tonality rectangle, order
// 1A, 1B, 2A, 2B, ..., 12A, 12B) - any color drift breaks this check.
import { camelotCode, camelotColor, tonalityTitle } from "../src/lib/tonality.ts";

const MAJOR_NUM = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1]; // index C..B
const MINOR_NUM = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10];

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

for (let key = 0; key < 12; key++) {
  assert(camelotCode({ key, mode: 1 }) === `${MAJOR_NUM[key]}B`, `major key ${key}: ${camelotCode({ key, mode: 1 })} != ${MAJOR_NUM[key]}B`);
  assert(camelotCode({ key, mode: 0 }) === `${MINOR_NUM[key]}A`, `minor key ${key}: ${camelotCode({ key, mode: 0 })} != ${MINOR_NUM[key]}A`);
  // relative pair: major key i and minor key (i+9)%12 share the Camelot number
  assert(MAJOR_NUM[key] === MINOR_NUM[(key + 9) % 12], `relative pair mismatch at key ${key}`);
}

// anchors
const anchors = [
  [[0, 1], "8B"], [[9, 0], "8A"], [[4, 1], "12B"], [[6, 0], "11A"],
  [[4, 0], "9A"], [[7, 1], "9B"], [[8, 0], "1A"],
];
for (const [[key, mode], code] of anchors) {
  assert(camelotCode({ key, mode }) === code, `anchor (${key},${mode}): ${camelotCode({ key, mode })} != ${code}`);
}

// D-537: exact expected colors per Camelot position, order 1A, 1B, 2A, 2B, ..., 12A, 12B
const EXPECTED_COLORS = [
  "#6ef4e0", "#0fedcb", "#8af5b2", "#43ef84", "#b9f898", "#89f251",
  "#ffe093", "#ffcd4e", "#ffc5af", "#ffa27e", "#ffbbc2", "#ff8b97",
  "#ffb0d0", "#ff86b7", "#f5b3e8", "#ef88dc", "#e2bdff", "#cf93ff",
  "#c1d1ff", "#a4bbff", "#99e8fc", "#5bdafa", "#6ef4f4", "#0fedec",
];

// colors: 24 distinct fixed colors, deterministic per code, exact D-537 values
const colors = new Set();
let pos = 0;
for (let num = 1; num <= 12; num++) {
  for (const mode of [0, 1]) { // A (minor) then B (major) per number
    // find a (key, mode) that maps to this Camelot number
    const key = mode === 1 ? MAJOR_NUM.indexOf(num) : MINOR_NUM.indexOf(num);
    const c = camelotColor({ key, mode });
    assert(/^#[0-9a-f]{6}$/.test(c), `color format (${key},${mode}): ${c}`);
    assert(c === EXPECTED_COLORS[pos], `D-537 color ${num}${mode === 1 ? "B" : "A"}: ${c} != ${EXPECTED_COLORS[pos]}`);
    pos++;
    colors.add(c + "|" + camelotCode({ key, mode }));
    assert(tonalityTitle({ key, mode }).endsWith(mode === 1 ? "Dur" : "Moll"), `title (${key},${mode})`);
  }
}
assert(colors.size === 24, `24 distinct (color, code) pairs expected: ${colors.size}`);

if (failures) {
  console.error(`${failures} tonality unit check(s) failed`);
  process.exit(1);
}
console.log("tonality unit check: all 24 Camelot codes + relative pairs OK");
