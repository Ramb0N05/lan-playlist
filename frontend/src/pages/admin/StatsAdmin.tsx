// ANF-083, ANF-084, ANF-140: live statistics with charts + export buttons.
import { usePollingQuery } from "../../hooks/polling";
import type { LiveStats } from "../../api/types";
import { Card, formatDuration, formatSec } from "../../components/ui";
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

export function StatsAdmin() {
  const stats = usePollingQuery<LiveStats>(["live-stats"], "/api/admin/stats/live");
  const s = stats.data;

  const chartData = (s?.per_user ?? []).map((u) => ({ name: u.username, Minuten: Math.round(u.total_ms / 60000) }));
  const dayData = Object.entries(s?.adds_per_day ?? {}).map(([day, count]) => ({ Tag: day, Zugaben: count }));

  return (
    <div className="space-y-4" data-testid="stats-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Live-Statistik</h2>
        <div className="space-y-1 text-sm" data-testid="stats-overview">
          <div>Gesamtzahl Songs: {s?.total_songs ?? 0}</div>
          <div>Gesamtlaufzeit: {s ? formatDuration(s.total_duration_ms) : "–"}</div>
        </div>
        <table className="mt-2 w-full text-left text-sm" data-testid="stats-users">
          <thead>
            <tr className="text-neutral-400">
              <th>Nutzer</th>
              <th>Songs</th>
              <th>Verbraucht</th>
              <th>Restbudget</th>
            </tr>
          </thead>
          <tbody>
            {s?.budgets?.map((b) => (
              <tr key={b.user_id}>
                <td>{b.username}</td>
                <td>{s.per_user.find((u) => u.username === b.username)?.songs ?? 0}</td>
                <td data-testid={`consumed-${b.user_id}`}>{formatDuration(s.per_user.find((u) => u.username === b.username)?.total_ms ?? 0)}</td>
                <td data-testid={`budget-${b.user_id}`}>
                  {formatSec(b.budget_remaining_sec)} (davon {formatSec(b.bonus_sec)} Bonus)
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
      <Card>
        <h2 className="mb-2 text-lg font-semibold">Verbrauch je Nutzer (Minuten)</h2>
        <div className="h-48" data-testid="chart-users">
          <ResponsiveContainer>
            <BarChart data={chartData}>
              <XAxis dataKey="name" />
              <YAxis />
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
            <BarChart data={dayData}>
              <XAxis dataKey="Tag" />
              <YAxis />
              <Tooltip />
              <Bar dataKey="Zugaben" fill="#6366f1" />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </Card>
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
    </div>
  );
}
