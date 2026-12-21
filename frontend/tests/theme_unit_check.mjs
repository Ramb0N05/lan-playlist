// D-622: unit check of the plugin-based theme application (frontend/src/lib/theme.ts)
// - run with plain Node (type stripping) against a minimal document stub, wired into
// ui_dom_check.py so it runs in the ui-tests CI job. Properties: an enabled theme
// plugin id applies its tokens on :root, sets data-theme on <html> and loads its
// overrides.css as a <link>; an unknown/disabled id falls back to the :root
// fallback tokens (THEME-1), removes data-theme and unloads the overrides link.
import { applyTheme, DEFAULT_THEME } from "../src/lib/theme.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// minimal DOM stub
const htmlEl = {
  style: {
    props: {},
    setProperty(k, v) { this.props[k] = v; },
    removeProperty(k) { delete this.props[k]; },
  },
  dataset: {},
};
const headLinks = [];
globalThis.document = {
  documentElement: htmlEl,
  createElement: () => {
    const link = { rel: "", href: "", dataset: {}, removed: false, remove() { this.removed = true; const i = headLinks.indexOf(this); if (i >= 0) headLinks.splice(i, 1); } };
    return link;
  },
  head: { appendChild: (l) => headLinks.push(l) },
};

const THEMES = [
  { plugin: "theme-light", name: "Hell", tokens: { "--bg-page": "#f5f5f4", "color-scheme": "light" }, css: "theme/overrides.css" },
  { plugin: "theme-dark", name: "Dunkel", tokens: { "--bg-page": "#0b0f19" } },
  { plugin: "theme-black", name: "Schwarz", tokens: { "--bg-page": "#000000" } },
];

// 1) known plugin id: tokens applied, data-theme set, overrides.css loaded (light only)
applyTheme("theme-light", THEMES);
assert(htmlEl.dataset.theme === "theme-light", "data-theme must be theme-light");
assert(htmlEl.style.props["--bg-page"] === "#f5f5f4", "light --bg-page token applied");
assert(htmlEl.style.props["color-scheme"] === "light", "light color-scheme applied");
assert(headLinks.length === 1 && headLinks[0].href === "/plugins-static/theme-light/theme/overrides.css", "overrides link must point at /plugins-static/theme-light/theme/overrides.css");

// 2) switch to dark: tokens replaced, old link removed, no new link (no css)
applyTheme("theme-dark", THEMES);
assert(htmlEl.dataset.theme === "theme-dark", "data-theme must be theme-dark");
assert(htmlEl.style.props["--bg-page"] === "#0b0f19", "dark --bg-page token applied");
assert(!("color-scheme" in htmlEl.style.props), "light-only token must be removed");
assert(headLinks.length === 0, "overrides link must be removed for theme-dark");

// 3) unknown/disabled id -> fallback: tokens cleared, data-theme removed, no link
applyTheme("theme-unknown", THEMES);
assert(!("theme" in htmlEl.dataset), "unknown theme must remove data-theme");
assert(Object.keys(htmlEl.style.props).length === 0, "unknown theme must clear all plugin tokens (THEME-1 :root fallback)");
assert(headLinks.length === 0, "unknown theme must not load overrides");

// 4) default theme id constant
assert(DEFAULT_THEME === "theme-dark", "DEFAULT_THEME must be theme-dark");

if (failures) {
  console.error(`${failures} theme_unit_check failure(s)`);
  process.exit(1);
}
console.log("theme_unit_check: all applyTheme fallback/plugin cases passed");
