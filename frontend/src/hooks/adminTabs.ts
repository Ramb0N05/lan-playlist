// PLG-ANF-011 (MOD-F1): admin tabs = core tabs plus plugin tabs contributed via
// GET /api/admin/plugins/ui (hook admin.ui). Plugin tabs with a permission are only
// shown when the current user has it.
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { PluginUiResponse, PluginTabDescriptor } from "../api/types";

export type AdminTab = [string, string, string]; // [key, label, permission]

export function useAdminTabs(
  coreTabs: AdminTab[],
  hasPerm: (p: string) => boolean,
  canAdmin: boolean,
): { tabs: AdminTab[]; pluginTabs: Record<string, PluginTabDescriptor> } {
  const ui = useQuery<PluginUiResponse>({
    queryKey: ["admin-plugin-ui"],
    queryFn: () => api.get("/api/admin/plugins/ui"),
    enabled: canAdmin,
    retry: false,
    staleTime: 30_000,
  });
  const descriptors: Record<string, PluginTabDescriptor> = {};
  const pluginTabs: AdminTab[] = [];
  for (const t of ui.data?.tabs ?? []) {
    if (t.permission && !hasPerm(t.permission)) continue;
    descriptors[t.key] = t;
    pluginTabs.push([t.key, t.label, t.permission ?? ""]);
  }
  return { tabs: [...coreTabs, ...pluginTabs], pluginTabs: descriptors };
}
