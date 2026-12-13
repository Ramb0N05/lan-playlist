// ANF-082: audit log with filters and revert buttons.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AuditEntry } from "../../api/types";
import { Button, Card, Input, Select } from "../../components/ui";
import { auditEntriesToLogText, auditFileName, downloadTextFile } from "../../lib/export";

// MOD-140: concrete payload details per action type (never the token for device_token_rotate).
function PayloadDetails({ entry }: { entry: AuditEntry }) {
  const p = (entry.payload ?? {}) as Record<string, any>;
  if (entry.action === "playback_command") {
    return (
      <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>
        {"Befehl: "}{p.action} · {"Kanal: "}{p.channel}
        {p.device_id != null && <> · {"Gerät: "}{p.device_id}</>} · {"Args: "}{JSON.stringify(p.args ?? {})}
      </span>
    );
  }
  if (entry.action === "config_change") {
    if (p.key !== undefined) {
      return (
        <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>
          {String(p.key)}: {JSON.stringify(p.old_value)} → {JSON.stringify(p.new_value)}
        </span>
      );
    }
    const changes = (p.changes ?? p.config_changes) as Record<string, unknown> | undefined;
    if (changes) {
      return (
        <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>
          {Object.entries(changes).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join(", ")}
        </span>
      );
    }
    return <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>{JSON.stringify(p)}</span>;
  }
  if (entry.action === "song_add" || entry.action === "song_add_override") {
    const userLabel = p.added_by ?? (p.added_by_user_id ?? p.user_id != null ? `Nutzer ${p.added_by_user_id ?? p.user_id}` : "privilegiert");
    return (
      <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>
        {"Titel: "}{p.title ?? "–"} · {"Interpret: "}{p.artist ?? "–"} · {"Nutzer: "}{userLabel}
      </span>
    );
  }
  if (entry.action === "device_token_rotate") {
    return <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>{"Gerät: "}{p.device_id}</span>; // never the token
  }
  return <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>{JSON.stringify(p)}</span>;
}

export function AuditAdmin() {
  const queryClient = useQueryClient();
  const [actionFilter, setActionFilter] = useState("");
  const [userFilter, setUserFilter] = useState("");
  const [fromFilter, setFromFilter] = useState("");
  const [overrideFilter, setOverrideFilter] = useState(""); // T4: "true" -> nur Overrides
  const params = new URLSearchParams();
  if (actionFilter) params.set("action", actionFilter);
  if (userFilter) params.set("user", userFilter);
  if (fromFilter) params.set("from", fromFilter);
  if (overrideFilter) params.set("override", overrideFilter);
  const entries = usePollingQuery<{ entries: AuditEntry[]; actions: string[] }>(
    ["audit", actionFilter, userFilter, fromFilter, overrideFilter],
    `/api/admin/audit?${params}`,
  );
  // T4: action filter options come from the backend ACTIONS definition
  const actionOptions = entries.data?.actions ?? [];
  // MOD-386: export builds the file from the currently loaded entries (filters applied)
  const loaded = entries.data?.entries ?? [];
  const exportLog = () =>
    downloadTextFile(auditFileName("log"), auditEntriesToLogText(loaded), "text/plain;charset=utf-8");
  const exportJson = () =>
    downloadTextFile(auditFileName("json"), JSON.stringify(loaded, null, 2), "application/json;charset=utf-8");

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
            {actionOptions.map((a) => (
              <option key={a} value={a}>{a}</option>
            ))}
          </Select>
          <Select value={overrideFilter} onChange={(e) => setOverrideFilter(e.target.value)} data-testid="filter-override">
            <option value="">Alle Einträge</option>
            <option value="true">Nur Overrides</option>
          </Select>
          <Input placeholder="Actor-ID" value={userFilter} onChange={(e) => setUserFilter(e.target.value)} data-testid="filter-user" />
          <Input placeholder="Von (ISO)" value={fromFilter} onChange={(e) => setFromFilter(e.target.value)} data-testid="filter-from" />
        </div>
        {/* D-107: export buttons live in their own row below the filter row */}
        <div className="mb-2 flex flex-wrap gap-2" data-testid="audit-exports">
          <Button variant="ghost" onClick={exportLog} testId="export-log-audit">
            Als .log exportieren
          </Button>
          <Button variant="ghost" onClick={exportJson} testId="export-json-audit">
            Als JSON exportieren
          </Button>
        </div>
        <ul className="space-y-1 text-sm" data-testid="audit-list">
          {entries.data?.entries?.map((e) => (
            <li
              key={e.id}
              // T7: same wrapping row pattern as LogsAdmin (flex-wrap items-baseline gap-x-2)
              className={`flex flex-wrap items-baseline gap-x-2 ${e.is_override ? "rounded border border-amber-600/70 px-2 py-1" : ""}`}
              data-testid={`audit-${e.id}`}
            >
              <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
                <span>
                  {new Date(e.ts).toLocaleString("de-DE")} · {e.actor} · {e.action}
                  {e.reverted ? " · REVERTED" : ""}
                </span>
                {e.is_override && (
                  <span className="rounded bg-amber-800 px-1 text-xs" data-testid={`override-badge-${e.id}`}>
                    Override
                  </span>
                )}
                <PayloadDetails entry={e} />
                {/* T4: the comment is always rendered on its own line when present */}
                {e.comment && (
                  <span className="break-all text-neutral-400" data-testid={`audit-comment-${e.id}`}>
                    Kommentar: {e.comment}
                  </span>
                )}
              </span>
              {e.revertible && !e.reverted && (
                // D-107: revert buttons use the soft danger variant (testid unchanged)
                <Button variant="dangerSoft" onClick={() => revert.mutate(e.id)} testId={`revert-${e.id}`}>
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
