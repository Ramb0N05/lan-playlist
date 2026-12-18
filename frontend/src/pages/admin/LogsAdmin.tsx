// MOD-130: Backend-Log and Daemon-Log tabs (polling), entries with level colors (ERROR red, WARNING orange).
// MOD-374: one filter row per tab above the list (same look as the audit filters: flex flex-wrap gap-2),
// filters are applied server-side and included in the query key, so polling continues.
// MOD-379: per tab two export buttons in the filter row (client-side only): the currently
// loaded entries (active filters respected) as .log or JSON file download.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { usePollingQuery } from "../../hooks/polling";
import type { LogEntry } from "../../api/types";
import { Button, Card, Input, Select } from "../../components/ui";
import { ConfirmDialog } from "../../components/Dialog";
import { downloadTextFile, logFileName, logsToLogText } from "../../lib/export";
import { formatDateTime } from "../../lib/datetime";

interface DeviceItem {
  id: number;
  name: string;
  last_seen: string | null;
  daemon_version: string | null; // D-500
}

const LEVEL_CLASS: Record<string, string> = {
  ERROR: "text-red-400",
  WARNING: "text-amber-400",
};

const LOG_LEVELS = ["ERROR", "WARNING", "INFO", "DEBUG"];

function levelClass(level: string): string {
  return LEVEL_CLASS[level] ?? "text-neutral-300";
}

export function LogsAdmin({ source }: { source: "backend" | "daemon" }) {
  const queryClient = useQueryClient();
  // D-451: "Leeren" deletes all entries of this store (confirm first), then refetch
  const clearLogs = useMutation({
    mutationFn: () => api.del(`/api/admin/logs/${source}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["admin-logs"] }),
  });
  const [level, setLevel] = useState("");
  const [loggerFilter, setLoggerFilter] = useState("");
  const [textFilter, setTextFilter] = useState("");
  const [deviceFilter, setDeviceFilter] = useState("");
  // D-602: "Leeren" opens a forced confirm dialog (replaces window.confirm)
  const [confirmClear, setConfirmClear] = useState(false);
  const params = new URLSearchParams();
  params.set("limit", "200");
  if (level) params.set("level", level);
  if (loggerFilter) params.set("logger", loggerFilter);
  if (textFilter) params.set("q", textFilter);
  if (source === "daemon" && deviceFilter) params.set("device_id", deviceFilter);
  const logs = usePollingQuery<{ entries: LogEntry[] }>(
    ["admin-logs", source, level, loggerFilter, textFilter, deviceFilter],
    `/api/admin/logs/${source}?${params}`,
  );
  // MOD-362: last heartbeat of the (first) device shown under the Daemon-Log heading
  const devices = usePollingQuery<{ devices: DeviceItem[] }>(["admin-devices"], "/api/admin/devices");
  const title = source === "backend" ? "Backend-Log" : "Daemon-Log";
  const lastSeen = source === "daemon" ? devices.data?.devices?.[0]?.last_seen ?? null : null;
  // D-500: daemon version of the reporting device - persistent display value, also when offline
  const daemonVersion = source === "daemon" ? devices.data?.devices?.[0]?.daemon_version ?? null : null;
  // MOD-379: export builds the file from the currently loaded entries (filters applied)
  const entries = logs.data?.entries ?? [];
  const exportLog = () =>
    downloadTextFile(logFileName(source, "log"), logsToLogText(entries), "text/plain;charset=utf-8");
  const exportJson = () =>
    downloadTextFile(logFileName(source, "json"), JSON.stringify(entries, null, 2), "application/json;charset=utf-8");
  return (
    <div data-testid={`logs-admin-${source}`}>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">{title}</h2>
        {source === "daemon" && (
          <>
            <div className="mb-2 text-sm" data-testid="daemon-last-heartbeat">
              Letzter Heartbeat: {lastSeen ? formatDateTime(lastSeen) : "-"}
            </div>
            <div className="mb-2 text-sm" data-testid="daemon-version">
              Daemon-Version: {daemonVersion ?? "-"}
            </div>
          </>
        )}
        <div className="mb-2 flex flex-wrap gap-2" data-testid={`log-filters-${source}`}>
          <Select value={level} onChange={(e) => setLevel(e.target.value)} data-testid={`log-filter-level-${source}`}>
            <option value="">Alle Level</option>
            {LOG_LEVELS.map((l) => (
              <option key={l} value={l}>{l}</option>
            ))}
          </Select>
          <Input placeholder="Logger (enthält)" value={loggerFilter} onChange={(e) => setLoggerFilter(e.target.value)} data-testid={`log-filter-logger-${source}`} />
          <Input placeholder="Text (enthält)" value={textFilter} onChange={(e) => setTextFilter(e.target.value)} data-testid={`log-filter-q-${source}`} />
          {source === "daemon" && (
            <Input placeholder="Gerät" value={deviceFilter} onChange={(e) => setDeviceFilter(e.target.value)} data-testid="log-filter-device-daemon" />
          )}
        </div>
        {/* D-107: export buttons live in their own row below the filter row */}
        <div className="mb-2 flex flex-wrap gap-2" data-testid={`log-exports-${source}`}>
          <Button variant="ghost" onClick={exportLog} testId={`export-log-${source}`}>
            Als .log exportieren
          </Button>
          <Button variant="ghost" onClick={exportJson} testId={`export-json-${source}`}>
            Als JSON exportieren
          </Button>
          {/* D-451: "Leeren" deletes all entries of this log store, with confirmation */}
          <Button
            variant="dangerSoft"
            onClick={() => setConfirmClear(true)}
            testId={`clear-log-${source}`}
          >
            Leeren
          </Button>
        </div>
        <ul className="space-y-1 text-sm" data-testid={`log-list-${source}`}>
          {logs.data?.entries?.map((e, i) => (
            <li key={`${e.boot_id ?? ""}-${e.seq ?? i}`} className="flex flex-wrap items-baseline gap-x-2" data-testid={`log-entry-${source}`}>
              <span className="text-neutral-500">{e.ts ? formatDateTime(e.ts) : "–"}</span>
              <span className={levelClass(e.level)} data-testid={`log-level-${e.level}`}>{e.level}</span>
              <span className="text-neutral-500">{e.logger}{e.device_id !== undefined ? ` · Gerät ${e.device_id}` : ""}</span>
              <span className="break-all">{e.message}</span>
            </li>
          ))}
          {!logs.data?.entries?.length && <li className="text-neutral-500">Keine Einträge.</li>}
        </ul>
      </Card>
      {confirmClear && (
        // D-602: forced confirm dialog over the shared helper (text unchanged from window.confirm)
        <ConfirmDialog
          dialogKey={`clear-log-${source}`}
          message={`${title} wirklich vollständig leeren? Alle Einträge werden gelöscht.`}
          confirmLabel="Leeren"
          onConfirm={() => {
            setConfirmClear(false);
            clearLogs.mutate();
          }}
          onCancel={() => setConfirmClear(false)}
        />
      )}
    </div>
  );
}
