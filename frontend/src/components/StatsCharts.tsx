// E7: shared chart block for the public home (prefix "chart-public") and the
// monitoring page (prefix "chart-monitoring") - both read the same data source
// (/api/public/stats/charts) and render exact copies: users, days, plays per song
// (vertical bars, dynamic height), partial plays per song.
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

export interface StatsChartData {
  per_user: { name: string; songs: number; minutes: number }[];
  adds_per_day: { day: string; count: number }[];
  plays_per_song: { title: string; plays: number; position: number }[]; // B1: position for the category labels
  partial_plays_per_song: { title: string; plays: number; position: number }[]; // E2: partially played songs
}

export function StatsCharts({ data, prefix }: { data: StatsChartData | undefined; prefix: string }) {
  // B6: plays chart data (drives the dynamic chart height); B1: category label "#{position} {title}"
  const playsData = (data?.plays_per_song ?? []).map((p) => ({ name: `#${p.position} ${p.title}`, Abspielungen: p.plays }));
  // E2: identical representation for partially played songs
  const partialPlaysData = (data?.partial_plays_per_song ?? []).map((p) => ({ name: `#${p.position} ${p.title}`, Teilweise: p.plays }));
  return (
    <div className="space-y-4">
      {/* B1: heading outside the chart wrapper; the chart alone owns a fixed height
          so ResponsiveContainer always measures a definite size; bar entry animation
          disabled so resizes/refetches can never freeze bars at width 0 */}
      <div data-testid={`${prefix}-users`}>
        <h3 className="mb-1 text-sm font-semibold">Songs je Nutzer</h3>
        <div className="h-32">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={(data?.per_user ?? []).map((u) => ({ name: u.name, Songs: u.songs }))}>
              <XAxis dataKey="name" />
              <YAxis allowDecimals={false} />
              <Tooltip />
              <Bar dataKey="Songs" fill="#10b981" isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
      <div data-testid={`${prefix}-days`}>
        <h3 className="mb-1 text-sm font-semibold">Zugaben je Tag</h3>
        <div className="h-32">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={(data?.adds_per_day ?? []).map((d) => ({ Tag: d.day, Zugaben: d.count }))}>
              <XAxis dataKey="Tag" />
              <YAxis allowDecimals={false} />
              <Tooltip />
              <Bar dataKey="Zugaben" fill="#6366f1" isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
      {/* B6: horizontal bars with a category axis and a height that grows with the
          entry count, so every song title stays fully readable */}
      <div style={{ height: Math.max(160, 56 + playsData.length * 30) }} data-testid={`${prefix}-plays`}>
        <h3 className="mb-1 text-sm font-semibold">Abspielungen je Song</h3>
        <div style={{ height: "calc(100% - 1.5rem)" }}>
          <ResponsiveContainer width="100%" height="100%">
            <BarChart layout="vertical" data={playsData}>
              <XAxis type="number" allowDecimals={false} />
              <YAxis type="category" dataKey="name" width={150} interval={0} tick={{ fontSize: 12 }} />
              <Tooltip />
              <Bar dataKey="Abspielungen" fill="#f59e0b" isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
      {/* E2: partially played songs - identical representation as "Abspielungen je Song" */}
      <div style={{ height: Math.max(160, 56 + partialPlaysData.length * 30) }} data-testid={`${prefix}-partial-plays`}>
        <h3 className="mb-1 text-sm font-semibold">Teilweise Abspielungen je Song</h3>
        <div style={{ height: "calc(100% - 1.5rem)" }}>
          <ResponsiveContainer width="100%" height="100%">
            <BarChart layout="vertical" data={partialPlaysData}>
              <XAxis type="number" allowDecimals={false} />
              <YAxis type="category" dataKey="name" width={150} interval={0} tick={{ fontSize: 12 }} />
              <Tooltip />
              <Bar dataKey="Teilweise" fill="#38bdf8" isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
    </div>
  );
}
