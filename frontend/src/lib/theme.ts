// D-452: per-user theme (light|dark|black, default dark). The theme lives as a class
// on the <html> element; the color tokens are defined in index.css.
export const THEMES = ["light", "dark", "black"] as const;
export type Theme = (typeof THEMES)[number];

export const THEME_LABELS: Record<Theme, string> = {
  light: "Hell",
  dark: "Dunkel",
  black: "Schwarz",
};

export function normalizeTheme(value: string | null | undefined): Theme {
  return (THEMES as readonly string[]).includes(value ?? "") ? (value as Theme) : "dark";
}

export function applyTheme(theme: string) {
  const t = normalizeTheme(theme);
  const el = document.documentElement;
  el.classList.remove("light", "dark", "black");
  el.classList.add(t);
}

// PLG-ANF-011 (MOD-F4): theme plugins contribute CSS custom properties on :root
// (tokens from theme/tokens.json, served via GET /api/features). The per-user theme
// class above stays in charge of light/dark/black.
let pluginTokenKeys: string[] = [];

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
