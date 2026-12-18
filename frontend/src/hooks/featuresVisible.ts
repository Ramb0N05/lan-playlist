import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Me } from "../api/types";

// D-603: per-user visibility of the feature-group icons on the queue/my-songs cards.
// The state is persisted server-side like the theme (D-452: PUT /api/me/features-visible,
// field on the User row, delivered by /api/auth/me), so it survives across devices.
// The shared ["me"] query is only observed here (enabled: false) - App.tsx owns the
// fetch; anonymous visitors get no me data and keep a session-local state (default on).
export function useFeaturesVisible() {
  const queryClient = useQueryClient();
  const me = useQuery<Me>({
    queryKey: ["me"],
    queryFn: () => api.get<Me>("/api/auth/me"),
    enabled: false, // observe the shared cache only - never fetch from here
    retry: false,
    staleTime: Infinity,
  }).data;
  // local override gives instant feedback; it resets whenever the server value changes
  const [override, setOverride] = useState<boolean | null>(null);
  const serverValue = me?.features_visible;
  useEffect(() => {
    setOverride(null);
  }, [serverValue]);
  const featuresVisible = override ?? serverValue ?? true; // default: eingeblendet
  const mutation = useMutation({
    mutationFn: (v: boolean) => api.put("/api/me/features-visible", { features_visible: v }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["me"] }),
  });
  const toggleFeaturesVisible = () => {
    const v = !featuresVisible;
    setOverride(v);
    if (me) mutation.mutate(v); // persist only when logged in
  };
  return { featuresVisible, toggleFeaturesVisible };
}
