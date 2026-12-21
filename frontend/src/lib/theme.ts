// D-452 + D-622: per-user theme as a builtin theme plugin (theme-light|theme-dark|
// theme-black, default theme-dark). The active theme plugin contributes its CSS
// custom properties (theme/tokens.json via GET /api/features) on :root and its
// optional theme/overrides.css as a <link> (served via /plugins-static, THEME-3).
// The :root fallback tokens in index.css stay as the fallback for unknown or
// disabled theme ids (THEME-1); the theme is marked via data-theme on <html>.

export interface ThemePlugin {
  plugin: string;
  name: string | null;
  tokens?: Record<string, string>;
  css?: string;
}

export const DEFAULT_THEME = "theme-dark";

let pluginTokenKeys: string[] = [];
let overridesLink: HTMLLinkElement | null = null;

export function applyPluginThemeTokens(tokens: Record<string, string> | null): void {
  const el = document.documentElement;
  for (const k of pluginTokenKeys) el.style.removeProperty(k);
  pluginTokenKeys = [];
  if (tokens) {
    for (const [k, v] of Object.entries(tokens)) {
      el.style.setProperty(k, v);
      pluginTokenKeys.push(k);
    }
  }
}

function setOverridesCss(cssPath: string | null, pluginId: string): void {
  if (overridesLink) {
    overridesLink.remove();
    overridesLink = null;
  }
  if (!cssPath) return;
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = `/plugins-static/${pluginId}/${cssPath}`;
  link.dataset.themeOverrides = pluginId;
  document.head.appendChild(link);
  overridesLink = link;
}

// Apply a theme plugin by id: tokens on :root, data-theme on <html>, optional
// overrides.css <link>. Unknown/disabled id -> fallback :root tokens (THEME-1),
// data-theme removed, no overrides.
export function applyTheme(pluginId: string, themes: ThemePlugin[]): void {
  const el = document.documentElement;
  const active = themes.find((t) => t.plugin === pluginId);
  if (active) {
    applyPluginThemeTokens(active.tokens ?? null);
    el.dataset.theme = active.plugin;
    setOverridesCss(active.css ?? null, active.plugin);
  } else {
    applyPluginThemeTokens(null);
    delete el.dataset.theme;
    setOverridesCss(null, pluginId);
  }
}
