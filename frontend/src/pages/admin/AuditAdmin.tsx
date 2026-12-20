// ANF-082: audit log with filters and revert buttons.
// C6: every entry renders as a compact card (header line, human-readable payload line,
// optional comment line); the payload is formatted per action type - never raw JSON.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { AuditEntry } from "../../api/types";
import { Button, Card, Input, Select } from "../../components/ui";
import { ConfirmDialog } from "../../components/Dialog";
import { auditEntriesToLogText, auditFileName, downloadTextFile } from "../../lib/export";
import { formatDateTime } from "../../lib/datetime";

// C6: scalar formatting - booleans as an/aus, null as a dash, never JSON syntax
function fmtVal(v: unknown): string {
  if (v === null || v === undefined) return "–";
  if (typeof v === "boolean") return v ? "an" : "aus";
  return String(v);
}

// C6: fallback for unknown/future payloads - flat "Schlüssel: Wert" pairs, nested
// objects flattened one level deep; no braces, no quotes
function flattenPayload(p: Record<string, any>, prefix = ""): string[] {
  const out: string[] = [];
  for (const [k, v] of Object.entries(p)) {
    const key = prefix ? `${prefix} ${k}` : k;
    if (v && typeof v === "object" && !Array.isArray(v)) {
      out.push(...flattenPayload(v, key));
    } else if (Array.isArray(v)) {
      out.push(`${key}: ${v.map((x) => (x && typeof x === "object" ? flattenPayload(x).join(", ") : fmtVal(x))).join(", ")}`);
    } else {
      out.push(`${key}: ${fmtVal(v)}`);
    }
  }
  return out;
}

// C6: concrete, human-readable payload rendering per action type (MOD-140 payload fields)
function payloadText(action: string, p: Record<string, any>): string {
  switch (action) {
    case "song_add":
    case "song_add_override": {
      const userLabel = p.added_by ?? (p.added_by_user_id ?? p.user_id != null ? `Nutzer ${p.added_by_user_id ?? p.user_id}` : "privilegiert");
      return `Titel: ${p.title ?? "–"} · Interpret: ${p.artist ?? "–"} · Nutzer: ${userLabel}`;
    }
    case "song_remove":
    case "song_remove_override":
    case "song_hard_delete":
      return `Titel: ${p.title ?? "–"} · Interpret: ${p.artist ?? "–"}`;
    case "reorder":
      return `Position von ${p.from ?? "–"} nach ${p.to ?? "–"}`;
    case "song_assign":
    case "song_unassign":
      return `Nutzer: ${p.user ?? (p.user_id != null ? `Nutzer ${p.user_id}` : "–")}`;
    case "budget_correction": {
      const min = Math.round((p.delta_sec ?? 0) / 60);
      return `Delta: ${min >= 0 ? "+" : ""}${min} Min.`;
    }
    case "bonus_grant":
      return `+${p.bonus_min ?? "–"} Min.`;
    case "config_change": {
      if (p.key !== undefined) return `${p.key}: ${fmtVal(p.old_value)} -> ${fmtVal(p.new_value)}`;
      const changes = (p.changes ?? p.config_changes) as Record<string, unknown> | undefined;
      if (changes) return Object.entries(changes).map(([k, v]) => `${k}: ${fmtVal(v)}`).join(" · ");
      return flattenPayload(p).join(" · ");
    }
    case "playback_command": {
      const args = p.args && typeof p.args === "object" ? Object.entries(p.args).map(([k, v]) => `${k}: ${fmtVal(v)}`).join(", ") : "";
      return `Befehl: ${p.action ?? "–"} · Kanal: ${p.channel ?? "–"}${p.device_id != null ? ` · Gerät: ${p.device_id}` : ""}${args ? ` · Args: ${args}` : ""}`;
    }
    case "device_token_rotate":
      return `Gerät: ${p.device_id ?? "–"}`; // never the token
    case "login":
    case "login_failed":
      return `Nutzer: ${p.username ?? "–"}`;
    case "lockdown_change":
      return fmtVal(p.enabled);
    case "login_disabled_change": {
      const who = p.created_user ?? p.updated_user ?? p.deleted_user ?? (p.user_id != null ? `Nutzer ${p.user_id}` : null);
      return `Nutzer: ${who ?? "–"}${p.disabled !== undefined ? ` · ${fmtVal(p.disabled)}` : ""}`;
    }
    case "event_status_change":
      return p.deleted ? "gelöscht" : `Status: ${p.to ?? "–"}`;
    case "playlist_shuffle":
      return `Aktion: Shuffle${p.count != null ? ` (${p.count} Songs)` : ""}`;
    case "gaming_session_confirmed":
      return `Nutzer: ${Array.isArray(p.user_ids) ? p.user_ids.join(", ") : "–"}`;
    case "revert":
      return `Rückgängig gemacht: Eintrag ${p.reverts ?? "–"}${p.action ? ` (${p.action})` : ""}`;
    default:
      return flattenPayload(p).join(" · ");
  }
}

function PayloadDetails({ entry }: { entry: AuditEntry }) {
  return (
    <span className="break-all text-neutral-400" data-testid={`audit-details-${entry.id}`}>
      {payloadText(entry.action, (entry.payload ?? {}) as Record<string, any>)}
    </span>
  );
}

export function AuditAdmin() {
  const queryClient = useQueryClient();
  const [actionFilter, setActionFilter] = useState("");
  const [userFilter, setUserFilter] = useState("");
  const [fromFilter, setFromFilter] = useState("");
  const [overrideFilter, setOverrideFilter] = useState(""); // T4: "true" -> nur Overrides
  const [revertibleFilter, setRevertibleFilter] = useState(""); // C6: "true" -> nur Revertierbare
  const params = new URLSearchParams();
  if (actionFilter) params.set("action", actionFilter);
  if (userFilter) params.set("user", userFilter);
  if (fromFilter) params.set("from", fromFilter);
  if (overrideFilter) params.set("override", overrideFilter);
  if (revertibleFilter) params.set("revertible", revertibleFilter);
  const entries = usePollingQuery<{ entries: AuditEntry[]; actions: string[] }>(
    ["audit", actionFilter, userFilter, fromFilter, overrideFilter, revertibleFilter],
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

  // D-451: clear the whole audit log (explicit admin action, confirm first)
  const clearAudit = useMutation({
    mutationFn: () => api.del("/api/admin/audit"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["audit"] }),
  });
  // D-602: "Leeren" opens a forced confirm dialog (replaces window.confirm)
  const [confirmClear, setConfirmClear] = useState(false);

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
          {/* C6: directly behind the override filter - only entries with a revert function */}
          <Select value={revertibleFilter} onChange={(e) => setRevertibleFilter(e.target.value)} data-testid="filter-revertible">
            <option value="">Alle Einträge</option>
            <option value="true">Nur Revertierbare</option>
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
          {/* D-451: "Leeren" deletes all audit entries (aendert D-431), with confirmation */}
          <Button
            variant="dangerSoft"
            onClick={() => setConfirmClear(true)}
            testId="clear-audit"
          >
            Leeren
          </Button>
        </div>
        <ul className="space-y-2 text-sm" data-testid="audit-list">
          {entries.data?.entries?.map((e) => {
            // B3: exactly one accent applies, in this order - override red, revert amber, else neutral
            const isRevert = e.action === "revert" || e.revert_of_id != null;
            const accent = e.is_override ? "border-red-600/70" : isRevert ? "border-amber-600/70" : "border-neutral-800";
            return (
            <li
              key={e.id}
              // C6: compact card per entry; B3 accent per decision tree
              className={`rounded border p-2 ${accent}`}
              data-testid={`audit-${e.id}`}
            >
              <div className="flex flex-wrap items-center gap-x-2">
                <span>
                  {formatDateTime(e.ts)} · {e.actor} · {e.action}
                  {e.reverted ? " · REVERTED" : ""}
                </span>
                {e.is_override && (
                  <span className="rounded bg-red-800 px-1 text-xs" data-testid={`override-badge-${e.id}`}>
                    Override
                  </span>
                )}
                {!e.is_override && isRevert && (
                  <span className="rounded bg-amber-800 px-1 text-xs" data-testid={`revert-badge-${e.id}`}>
                    Revert
                  </span>
                )}
                {e.revertible && !e.reverted && (
                  // D-107: revert buttons use the soft danger variant (testid unchanged)
                  <Button variant="dangerSoft" onClick={() => revert.mutate(e.id)} testId={`revert-${e.id}`} className="ml-auto">
                    Revert
                  </Button>
                )}
              </div>
              {/* C6: line 2 - human-readable payload, never raw JSON */}
              <div className="mt-0.5">
                <PayloadDetails entry={e} />
              </div>
              {/* T4: the comment is always rendered on its own line when present */}
              {e.comment && (
                <div className="mt-0.5 break-all text-neutral-400" data-testid={`audit-comment-${e.id}`}>
                  Kommentar: {e.comment}
                </div>
              )}
            </li>
            );
          })}
        </ul>
      </Card>
      {confirmClear && (
        // D-602: forced confirm dialog over the shared helper (text unchanged from window.confirm)
        <ConfirmDialog
          dialogKey="clear-audit"
          message="Audit-Log wirklich vollständig leeren? Alle Einträge werden gelöscht."
          confirmLabel="Leeren"
          onConfirm={() => {
            setConfirmClear(false);
            clearAudit.mutate();
          }}
          onCancel={() => setConfirmClear(false)}
        />
      )}
    </div>
  );
}
