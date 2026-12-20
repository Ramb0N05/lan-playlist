// PLG-ANF-011 (MOD-F2): runtime feature-flag catalog. The core defaults (zaag,
// triplet_kick, reverse_bass, metal_wall) are always present; GET /api/features
// merges plugin-contributed flags with color/icon/priority on top. Pure logic,
// node-testable like lib/progress.ts.

export const CORE_FEATURE_FLAGS = ["zaag", "triplet_kick", "reverse_bass", "metal_wall"] as const;
export const CORE_FEATURE_FLAG_PRIORITY: readonly string[] = CORE_FEATURE_FLAGS;
export const CORE_FEATURE_COLORS: Record<string, string> = {
  zaag: "#ef4444",
  triplet_kick: "#a855f7",
  reverse_bass: "#3b82f6",
  metal_wall: "#f97316",
};

export interface FeatureCatalogEntry {
  flag: string;
  color?: string;
  icon?: string; // sanitized SVG string (server-side sanitized, RSK-6)
  priority?: number;
  plugin?: string;
}

const FALLBACK_COLOR = "#a3a3a3";

let entries = new Map<string, FeatureCatalogEntry>();

function seedCore() {
  entries = new Map();
  CORE_FEATURE_FLAGS.forEach((flag, i) => {
    entries.set(flag, { flag, color: CORE_FEATURE_COLORS[flag], priority: (i + 1) * 10 });
  });
}

seedCore();

// merge server-provided entries (core flags may be overridden, new flags appended)
export function applyFeatureCatalog(serverEntries: readonly FeatureCatalogEntry[] | null | undefined): void {
  if (!Array.isArray(serverEntries)) return;
  for (const e of serverEntries) {
    if (!e || typeof e.flag !== "string" || !/^[a-z0-9_]+$/.test(e.flag)) continue;
    const prev = entries.get(e.flag);
    entries.set(e.flag, {
      flag: e.flag,
      color: e.color ?? prev?.color ?? CORE_FEATURE_COLORS[e.flag] ?? FALLBACK_COLOR,
      icon: e.icon ?? prev?.icon,
      priority: e.priority ?? prev?.priority ?? 1000,
      plugin: e.plugin ?? prev?.plugin,
    });
  }
}

// test hook: restore the core-only catalog
export function resetFeatureCatalog(): void {
  seedCore();
}

export function catalogFlags(): string[] {
  return [...entries.keys()];
}

// effective priority order: by priority ascending, core flags keep their relative order
export function catalogPriority(): string[] {
  return [...entries.values()]
    .sort((a, b) => (a.priority ?? 1000) - (b.priority ?? 1000) || catalogFlags().indexOf(a.flag) - catalogFlags().indexOf(b.flag))
    .map((e) => e.flag);
}

export function catalogColor(flag: string): string {
  return entries.get(flag)?.color ?? FALLBACK_COLOR;
}

export function catalogIcon(flag: string): string | undefined {
  return entries.get(flag)?.icon;
}

export function isKnownFlag(flag: string): boolean {
  return entries.has(flag);
}
