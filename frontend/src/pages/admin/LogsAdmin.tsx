// MOD-130: Backend-Log and Daemon-Log tabs (polling), entries with level colors (ERROR red, WARNING orange).
import { usePollingQuery } from "../../hooks/polling";
import type { LogEntry } from "../../api/types";
import { Card } from "../../components/ui";

const LEVEL_CLASS: Record<string, string> = {
  ERROR: "text-red-400",
  WARNING: "text-amber-400",
};

function levelClass(level: string): string {
  return LEVEL_CLASS[level] ?? "text-neutral-300";
}

export function LogsAdmin({ source }: { source: "backend" | "daemon" }) {
  const logs = usePollingQuery<{ entries: LogEntry[] }>(["admin-logs", source], `/api/admin/logs/${source}?limit=200`);
  const title = source === "backend" ? "Backend-Log" : "Daemon-Log";
  return (
    <div data-testid={`logs-admin-${source}`}>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">{title}</h2>
        <ul className="space-y-1 text-sm" data-testid={`log-list-${source}`}>
          {logs.data?.entries?.map((e, i) => (
            <li key={`${e.boot_id ?? ""}-${e.seq ?? i}`} className="flex flex-wrap items-baseline gap-x-2" data-testid={`log-entry-${source}`}>
              <span className="text-neutral-500">{e.ts ? new Date(e.ts).toLocaleString("de-DE") : "–"}</span>
              <span className={levelClass(e.level)} data-testid={`log-level-${e.level}`}>{e.level}</span>
              <span className="text-neutral-500">{e.logger}{e.device_id !== undefined ? ` · Gerät ${e.device_id}` : ""}</span>
              <span className="break-all">{e.message}</span>
            </li>
          ))}
          {!logs.data?.entries?.length && <li className="text-neutral-500">Keine Einträge.</li>}
        </ul>
      </Card>
    </div>
  );
}
