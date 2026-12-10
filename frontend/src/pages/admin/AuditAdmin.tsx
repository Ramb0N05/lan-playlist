// ANF-082: audit log with filters and revert buttons.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AuditEntry } from "../../api/types";
import { Button, Card, Input, Select } from "../../components/ui";

export function AuditAdmin() {
  const queryClient = useQueryClient();
  const [actionFilter, setActionFilter] = useState("");
  const [userFilter, setUserFilter] = useState("");
  const [fromFilter, setFromFilter] = useState("");
  const params = new URLSearchParams();
  if (actionFilter) params.set("action", actionFilter);
  if (userFilter) params.set("user", userFilter);
  if (fromFilter) params.set("from", fromFilter);
  const entries = usePollingQuery<{ entries: AuditEntry[] }>(["audit", actionFilter, userFilter, fromFilter], `/api/admin/audit?${params}`);

  const revert = useMutation({
    mutationFn: (id: number) => api.post(`/api/admin/audit/${id}/revert`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["audit"] }),
  });

  return (
    <div data-testid="audit-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Audit-Log</h2>
        <div className="mb-2 flex flex-wrap gap-2" data-testid="audit-filters">
          <Select value={actionFilter} onChange={(e) => setActionFilter(e.target.value)} data-testid="filter-action">
            <option value="">Alle Aktionen</option>
            {["song_add", "song_remove", "reorder", "budget_correction", "bonus_grant", "song_assign", "song_unassign", "config_change", "login", "login_failed", "lockdown_change"].map((a) => (
              <option key={a} value={a}>{a}</option>
            ))}
          </Select>
          <Input placeholder="Actor-ID" value={userFilter} onChange={(e) => setUserFilter(e.target.value)} data-testid="filter-user" />
          <Input placeholder="Von (ISO)" value={fromFilter} onChange={(e) => setFromFilter(e.target.value)} data-testid="filter-from" />
        </div>
        <ul className="space-y-1 text-sm" data-testid="audit-list">
          {entries.data?.entries?.map((e) => (
            <li key={e.id} className="flex items-center justify-between gap-2" data-testid={`audit-${e.id}`}>
              <span>
                {new Date(e.ts).toLocaleString("de-DE")} · {e.actor} · {e.action}
                {e.reverted ? " · REVERTED" : ""}
              </span>
              {e.revertible && !e.reverted && (
                <Button variant="ghost" onClick={() => revert.mutate(e.id)} testId={`revert-${e.id}`}>
                  Revert
                </Button>
              )}
            </li>
          ))}
        </ul>
      </Card>
    </div>
  );
}
