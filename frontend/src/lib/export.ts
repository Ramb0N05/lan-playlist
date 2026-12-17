// MOD-379: client-side export of the admin log views (.log / JSON), built from the
// currently loaded entries (active filters respected) and downloaded via Blob.
// MOD-386: same pattern for the audit log (audit-log-{UTC}.log/.json).
import type { AuditEntry, LogEntry } from "../api/types";
import { api } from "../api/client";

export function utcFileTimestamp(d: Date = new Date()): string {
  // YYYY-MM-DDTHH-MM-SSZ (no colons, no millis)
  return d.toISOString().replace(/:/g, "-").replace(/\.\d+Z$/, "Z");
}

export function logFileName(source: "backend" | "daemon", ext: "log" | "json"): string {
  return `${source}-log-${utcFileTimestamp()}.${ext}`;
}

export function formatLogLine(e: LogEntry): string {
  const device = e.device_id !== undefined ? ` · Gerät ${e.device_id}` : "";
  return `${e.ts ?? ""} ${e.level} ${e.logger}${device} ${e.message}`;
}

export function logsToLogText(entries: LogEntry[]): string {
  if (!entries.length) return "";
  return entries.map(formatLogLine).join("\n") + "\n";
}

export function auditFileName(ext: "log" | "json"): string {
  return `audit-log-${utcFileTimestamp()}.${ext}`;
}

export function auditEntriesToLogText(entries: AuditEntry[]): string {
  if (!entries.length) return "";
  // one line per entry: ISO ts, actor, action, REVERTED marker, comment when present
  return entries
    .map((e) => `${e.ts ?? ""} ${e.actor} ${e.action}${e.reverted ? " REVERTED" : ""}${e.comment ? ` · ${e.comment}` : ""}`)
    .join("\n") + "\n";
}

export function downloadTextFile(filename: string, content: string, mimeType: string): void {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

// D-584: export one song's waveform recording (raw blocks + measurement history +
// feature flags + metrics) as a JSON download via the DB-only server endpoint
// /api/public/waveforms/{track_id}/export; 404 / network error -> returns false
export async function exportWaveformJson(trackId: string): Promise<boolean> {
  try {
    const data = await api.get<unknown>(`/api/public/waveforms/${encodeURIComponent(trackId)}/export`);
    downloadTextFile(`waveform-${trackId}-${utcFileTimestamp()}.json`, JSON.stringify(data, null, 2), "application/json");
    return true;
  } catch {
    return false;
  }
}
