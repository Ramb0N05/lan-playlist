// ANF-083, ANF-084, ANF-140: live statistics with charts + export buttons.
// WP-5 (D-083): API-call minute curve with day selection (on demand) + hourly counter.
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { usePollingQuery } from "../../hooks/polling";
import { api } from "../../api/client";
import type { ApiCallsDay, LiveStats, Me } from "../../api/types";
import { Card, formatDuration, formatSec } from "../../components/ui";
import { SongPlaysCharts, type StatsChartData } from "../../components/StatsCharts";
import { Bar, BarChart, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

// D-460: fixed row order of the quota families in the hourly counter card
const API_CALL_FAMILIES = ["search", "playlists", "player", "tracks", "me", "audio_analysis", "audio_features", "other"]; // D-515: audio_features family

const FAMILY_COLORS: Record<string, string> = {
  playlists: "#10b981",
  search: "#6366f1",
  player: "#f59e0b",
  tracks: "#ec4899",
  me: "#8b5cf6",
  audio_analysis: "#14b8a6", // D-453
  audio_features: "#f97316", // D-515
  other: "#9ca3af",
};

export function StatsAdmin() {
  const stats = usePollingQuery<LiveStats>(["live-stats"], "/api/admin/stats/live");
  const s = stats.data;
  // R6: the admin stats page shows the same plays/partial-plays song charts as the public
  // page (same data source, same removed rendering: ENTFERNT label, no position, gray bars)
  const charts = usePollingQuery<StatsChartData>(["public-charts"], "/api/public/stats/charts");
  // stats.export gates the export card: observe the shared ["me"] query owned by
  // App.tsx (never fetch from here); without the permission the card is not in the DOM
  const me = useQuery<Me>({ queryKey: ["me"], queryFn: () => api.get<Me>("/api/auth/me"), enabled: false, retry: false, staleTime: Infinity }).data;
  const canExport = !!me?.permissions?.["stats.export"];
  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  // on demand: no polling for the curve, only refetch when the day changes
  const apiCalls = useQuery<ApiCallsDay>({
    queryKey: ["api-calls", selectedDay ?? "default"],
    queryFn: () => api.get<ApiCallsDay>(`/api/admin/stats/api-calls${selectedDay ? `?day=${selectedDay}` : ""}`),
    refetchOnWindowFocus: false,
  });
  const dayData = apiCalls.data;
  const effectiveDay = selectedDay ?? dayData?.day ?? null;

  const chartData = (s?.per_user ?? []).map((u) => ({ name: u.username, Minuten: Math.round(u.total_ms / 60000) }));
  const addsPerDay = Object.entries(s?.adds_per_day ?? {}).map(([day, count]) => ({ Tag: day, Zugaben: count }));
  const families = Array.from(new Set((dayData?.minutes ?? []).flatMap((m) => Object.keys(m.counts))));
  const minuteData = (dayData?.minutes ?? []).map((m) => ({ minute: m.minute, ...m.counts }));

  return (
    <div className="space-y-4" data-testid="stats-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Live-Statistik</h2>
        <div className="space-y-1 text-sm" data-testid="stats-overview">
          <div>Gesamtzahl Songs: {s?.total_songs ?? 0}</div>
          <div>Gesamtlaufzeit: {s ? formatDuration(s.total_duration_ms) : "–"}</div>
        </div>
        {/* D-467: table design - first column takes the full remaining width, value columns
            only as much as needed and horizontally centered, alternating row background,
            no frame lines except the double border-top on the total row; cell testids stay */}
        <table className="mt-2 w-full text-left text-sm" data-testid="stats-users">
          <thead>
            <tr className="text-neutral-400">
              <th className="w-full font-normal">Nutzer</th>
              <th className="whitespace-nowrap text-center">Songs</th>
              <th className="whitespace-nowrap text-center">Verbraucht</th>
              <th className="whitespace-nowrap text-center">Restbudget</th>
            </tr>
          </thead>
          <tbody>
            {s?.budgets?.map((b) => (
              <tr key={b.user_id} className="even:bg-[var(--bg-row-alt)]">
                <td className="w-full">{b.username}</td>
                <td className="text-center">{s.per_user.find((u) => u.username === b.username)?.songs ?? 0}</td>
                <td className="text-center" data-testid={`consumed-${b.user_id}`}>{formatDuration(s.per_user.find((u) => u.username === b.username)?.total_ms ?? 0)}</td>
                <td className="text-center" data-testid={`budget-${b.user_id}`}>
                  {formatSec(b.budget_remaining_sec)} (davon {formatSec(b.bonus_sec)} Bonus)
                </td>
              </tr>
            ))}
            {s?.budgets?.length ? (
              <tr style={{ borderTop: "double" }} className="even:bg-[var(--bg-row-alt)]">
                <td className="w-full">Gesamt</td>
                <td className="text-center">{s.budgets.reduce((acc, b) => acc + (s.per_user.find((u) => u.username === b.username)?.songs ?? 0), 0)}</td>
                <td className="text-center">
                  {formatDuration(s.budgets.reduce((acc, b) => acc + (s.per_user.find((u) => u.username === b.username)?.total_ms ?? 0), 0))}
                </td>
                <td className="text-center">
                  {formatSec(s.budgets.reduce((acc, b) => acc + b.budget_remaining_sec, 0))} (davon {formatSec(s.budgets.reduce((acc, b) => acc + b.bonus_sec, 0))} Bonus)
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </Card>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">API-Calls (aktuelle Stunde)</h2>
        {/* D-460 + D-467: table with one row per quota family in fixed order (zeros included),
            columns Familie | Aktuell | Vorherige Stunde; the total row is the last line,
            separated only by a double border-top; alternating row background, value cells
            centered, first column full width; testid api-calls-hour-counter stays on the table */}
        <table className="w-full text-left text-sm" data-testid="api-calls-hour-counter">
          <thead>
            <tr className="text-neutral-400">
              <th className="w-full font-normal">Familie</th>
              <th className="whitespace-nowrap text-center">Aktuell</th>
              <th className="whitespace-nowrap text-center">Vorherige Stunde</th>
            </tr>
          </thead>
          <tbody>
            {API_CALL_FAMILIES.map((f) => (
              <tr key={f} className="even:bg-[var(--bg-row-alt)]">
                <td className="w-full">{f}</td>
                <td className="text-center">{s?.api_calls_hour?.current_by_family?.[f] ?? 0}</td>
                <td className="text-center">{s?.api_calls_hour?.previous_by_family?.[f] ?? 0}</td>
              </tr>
            ))}
            <tr style={{ borderTop: "double" }} className="even:bg-[var(--bg-row-alt)]">
              <td className="w-full">Gesamt</td>
              <td className="text-center">{s?.api_calls_hour?.current ?? 0}</td>
              <td className="text-center">{s?.api_calls_hour?.previous ?? 0}</td>
            </tr>
          </tbody>
        </table>
      </Card>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">API-Calls je Minute</h2>
        <div className="mb-2 flex items-center gap-2 text-sm">
          <label htmlFor="api-calls-day-select">Tag:</label>
          <select
            id="api-calls-day-select"
            className="rounded border border-neutral-700 bg-neutral-800 px-2 py-1 text-sm"
            data-testid="api-calls-day-select"
            value={effectiveDay ?? ""}
            onChange={(e) => setSelectedDay(e.target.value)}
          >
            {(dayData?.days ?? []).map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </div>
        <div className="h-64" data-testid="api-calls-chart">
          <ResponsiveContainer>
            <LineChart data={minuteData}>
              <XAxis dataKey="minute" interval={119} stroke="var(--chart-axis)" tick={{ fontSize: 10, fill: "var(--chart-tick)" }} />
              <YAxis allowDecimals={false} stroke="var(--chart-axis)" tick={{ fontSize: 10, fill: "var(--chart-tick)" }} />
              <Tooltip />
              {families.map((f) => (
                <Line key={f} type="monotone" dataKey={f} stroke={FAMILY_COLORS[f] ?? "#9ca3af"} dot={false} isAnimationActive={false} />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      </Card>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Verbrauch je Nutzer (Minuten)</h2>
        <div className="h-48" data-testid="chart-users">
          <ResponsiveContainer>
            <BarChart data={chartData}>
              <XAxis dataKey="name" stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <YAxis stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <Tooltip />
              <Bar dataKey="Minuten" fill="#10b981" />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </Card>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Zugaben je Tag</h2>
        <div className="h-48" data-testid="chart-days">
          <ResponsiveContainer>
            <BarChart data={addsPerDay}>
              <XAxis dataKey="Tag" stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <YAxis stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <Tooltip />
              <Bar dataKey="Zugaben" fill="#6366f1" />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </Card>
      {/* R6: plays + partial-plays per song, identical to the public stats charts */}
      <Card>
        <SongPlaysCharts data={charts.data} prefix="chart-admin" />
      </Card>
      {canExport && (
        <Card>
          <h2 className="mb-2 text-lg font-semibold">Export</h2>
          <div className="flex gap-2" data-testid="export-box">
            <a className="rounded bg-emerald-600 px-3 py-1.5 text-sm text-white" href={`/api/admin/events/${s?.event_id ?? 0}/export?format=csv`} data-testid="export-csv">
              CSV exportieren
            </a>
            <a className="rounded bg-emerald-600 px-3 py-1.5 text-sm text-white" href={`/api/admin/events/${s?.event_id ?? 0}/export?format=json`} data-testid="export-json">
              JSON exportieren
            </a>
          </div>
          <div className="mt-1 text-xs text-neutral-500">Export erst nach Veranstaltungsende verfügbar (ANF-084).</div>
        </Card>
      )}
    </div>
  );
}
