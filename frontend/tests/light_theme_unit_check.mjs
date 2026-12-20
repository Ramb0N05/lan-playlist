// B7: light-theme contrast guard - every fixed dark background utility used in the
// sources must have a matching `html.light .bg-...` text-color rule in index.css, so
// dark badges/buttons never render dark text on a dark fill in the light theme.
// Run with plain Node, wired into ui_dom_check.py (ui-tests CI job).
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "..", "src");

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

const css = readFileSync(join(SRC, "index.css"), "utf8");
let failures = 0;
for (const cls of [...found].sort()) {
  const sel = `html.light .${cls.replace("/", "\\/")}`;
  const covered = css.includes(sel);
  if (!covered) {
    failures++;
    console.error(`FAIL: B7 - dark bg class ${cls} has no html.light text-color rule in index.css`);
  }
}

if (failures) {
  console.error(`${failures} light-theme contrast rule(s) missing`);
  process.exit(1);
}
console.log(`light_theme_unit_check: all ${found.size} dark bg classes covered (${[...found].sort().join(", ")})`);
