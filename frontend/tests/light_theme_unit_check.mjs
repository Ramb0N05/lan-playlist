// B7 + D-622: light-theme contrast guard - every fixed dark background utility used
// in the sources must have a matching `html[data-theme="theme-light"] .bg-...`
// text-color rule in the theme-light builtin plugin's theme/overrides.css, so dark
// badges/buttons never render dark text on a dark fill in the light theme.
// Run with plain Node, wired into ui_dom_check.py (ui-tests CI job).
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(HERE, "..", "src");
const THEME_LIGHT_CSS = join(HERE, "..", "..", "plugins", "builtin", "theme-light", "theme", "overrides.css");

function* walk(dir) {
  for (const e of readdirSync(dir)) {
    const p = join(dir, e);
    if (statSync(p).isDirectory()) yield* walk(p);
    else if (/\.(tsx?|css)$/.test(e)) yield p;
  }
}

const DARK_BG = /bg-(?:indigo|red|teal|emerald|amber|neutral)-\d+(?:\/\d+)?/g;
const found = new Set();
for (const file of walk(SRC)) {
  if (file.endsWith("index.css")) continue; // the rules themselves live there
  const text = readFileSync(file, "utf8");
  for (const m of text.matchAll(DARK_BG)) found.add(m[0]);
}

const css = readFileSync(THEME_LIGHT_CSS, "utf8");
let failures = 0;
for (const cls of [...found].sort()) {
  const sel = `html[data-theme="theme-light"] .${cls.replace("/", "\\/")}`;
  const covered = css.includes(sel);
  if (!covered) {
    failures++;
    console.error(`FAIL: B7 - dark bg class ${cls} has no theme-light text-color rule in ${THEME_LIGHT_CSS}`);
  }
}

if (failures) {
  console.error(`${failures} light-theme contrast rule(s) missing`);
  process.exit(1);
}
console.log(`light_theme_unit_check: all ${found.size} dark bg classes covered (${[...found].sort().join(", ")})`);
