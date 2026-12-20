// PLG-ANF-011 (MOD-F2): unit check of the runtime feature catalog
// (frontend/src/lib/featureCatalog.ts) - run with plain Node (type stripping), wired
// into ui_dom_check.py. Covers: core defaults present after reset, server entries merge
// (override color, add new flag, priority ordering), invalid entries ignored, unknown
// flag fallback color, catalog-aware group logic in featureFlags.ts.
import {
  applyFeatureCatalog,
  resetFeatureCatalog,
  catalogFlags,
  catalogPriority,
  catalogColor,
  catalogIcon,
  isKnownFlag,
  CORE_FEATURE_FLAGS,
} from "../src/lib/featureCatalog.ts";
import { buildFeatureGroups, tintColor, blockTintInfo } from "../src/lib/featureFlags.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};

// core defaults after reset
resetFeatureCatalog();
assert(catalogFlags().length === 4, "core catalog has 4 flags");
assert(catalogPriority()[0] === "zaag", "core priority starts with zaag");
assert(catalogColor("metal_wall") === "#f97316", "core color metal_wall");
assert(isKnownFlag("zaag") && !isKnownFlag("unknown_flag"), "isKnownFlag core/unknown");
assert(catalogColor("unknown_flag") === "#a3a3a3", "fallback color for unknown flag");
assert(catalogIcon("zaag") === undefined, "no icon in core catalog");

// merge server entries: override core color, add a plugin flag with icon + priority
applyFeatureCatalog([
  { flag: "zaag", color: "#ff0000", priority: 5 },
  { flag: "my_plugin_flag", color: "#00ff00", icon: "<svg></svg>", priority: 1, plugin: "demo" },
  { flag: "bad flag!", color: "#123" }, // invalid name -> ignored
  { flag: "" }, // empty -> ignored
]);
assert(catalogColor("zaag") === "#ff0000", "server overrides core color");
assert(isKnownFlag("my_plugin_flag"), "plugin flag known after merge");
assert(catalogIcon("my_plugin_flag") === "<svg></svg>", "plugin icon served");
assert(catalogPriority()[0] === "my_plugin_flag", "plugin priority 1 sorts first");
assert(catalogPriority()[1] === "zaag", "overridden core priority 5 sorts second");
assert(!catalogFlags().includes("bad flag!"), "invalid flag name ignored");

// catalog-aware group logic: plugin flag participates in winner vote and tint
applyFeatureCatalog([{ flag: "my_plugin_flag", color: "#00ff00", priority: 1 }]);
const groups = buildFeatureGroups({ 0: ["my_plugin_flag"], 1: ["my_plugin_flag"], 2: ["zaag"] });
assert(groups.length === 1, "one merged group");
assert(groups[0].winner === "my_plugin_flag", "plugin flag wins by majority with top priority");
assert(tintColor("my_plugin_flag").includes("#00ff00"), "tint uses plugin color");
const info = blockTintInfo({ 5: ["zaag", "my_plugin_flag"] }, 5);
assert(info.flags[0] === "my_plugin_flag" && info.flags[1] === "zaag", "block tint ordered by catalog priority");
assert(info.tooltip === "my_plugin_flag, zaag", "tooltip lists flags in order");

// reset restores core-only state
resetFeatureCatalog();
assert(!isKnownFlag("my_plugin_flag"), "reset drops plugin flags");
assert(catalogPriority()[0] === "zaag", "reset restores core order");

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("feature_catalog_unit_check OK");
