// PLG-ANF-011 (MOD-F2/F4): load the merged feature/theme catalog from the backend and
// apply it to the runtime catalog + plugin theme tokens. Public read-only endpoint.
import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { FeaturesResponse } from "../api/types";
import { applyFeatureCatalog } from "../lib/featureCatalog";
import { applyPluginThemeTokens } from "../lib/theme";

export function useFeatureCatalog() {
  const q = useQuery<FeaturesResponse>({ queryKey: ["features"], queryFn: () => api.get("/api/features"), retry: false, staleTime: 30_000 });
  useEffect(() => {
    if (q.data) {
      applyFeatureCatalog(q.data.features);
      const theme = q.data.themes.find((t) => t.tokens);
      applyPluginThemeTokens(theme?.tokens ?? null);
    }
  }, [q.data]);
  return q;
}
