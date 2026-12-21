// PLG-ANF-011 (MOD-F2/F4): load the merged feature/theme catalog from the backend and
// apply the feature flags to the runtime catalog. The theme plugins are consumed by
// App.tsx (applyTheme with the per-user theme id). Public read-only endpoint.
import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { FeaturesResponse } from "../api/types";
import { applyFeatureCatalog } from "../lib/featureCatalog";

export function useFeatureCatalog() {
  const q = useQuery<FeaturesResponse>({ queryKey: ["features"], queryFn: () => api.get("/api/features"), retry: false, staleTime: 30_000 });
  useEffect(() => {
    if (q.data) {
      applyFeatureCatalog(q.data.features);
    }
  }, [q.data]);
  return q;
}
