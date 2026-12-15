// E7: shared chart block for the public home (prefix "chart-public") and the
// monitoring page (prefix "chart-monitoring") - both read the same data source
// (/api/public/stats/charts) and render exact copies: users, days, plays per song
// (vertical bars, dynamic height), partial plays per song.
import { useEffect, useState } from "react";
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

// D-455: viewport query for the partial-plays label decision tree (below md = mobile)
function useIsBelowMd(): boolean {
  const [below, setBelow] = useState(() => window.matchMedia("(max-width: 767px)").matches);
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const onChange = () => setBelow(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return below;
}

// D-464: single-line category label with ellipsis when the title overflows the reserved
// label width; the "#{position}" prefix always stays fully readable (~0.6 * fontSize per char)
function ellipsizeTick(position: number, title: string, maxWidthPx: number): string {
  const prefix = `#${position}`;
  const full = `${prefix} ${title}`;
  const maxChars = Math.max(prefix.length + 2, Math.floor(maxWidthPx / 7.2));
  if (full.length <= maxChars) return full;
  const keep = Math.max(1, maxChars - prefix.length - 2);
  return `${prefix} ${title.slice(0, keep).trimEnd()}\u2026`;
}

export interface StatsChartData {
  per_user: { name: string; songs: number; minutes: number }[];
  adds_per_day: { day: string; count: number }[];
  plays_per_song: { title: string; plays: number; position: number }[]; // B1: position for the category labels
  partial_plays_per_song: { title: string; plays: number; position: number }[]; // E2: partially played songs
}

export function StatsCharts({ data, prefix }: { data: StatsChartData | undefined; prefix: string }) {
  // D-455: below md the partial-plays labels show the title like the plays chart;
  // from md only "#{position}" with a reserved label width of at most 48px
  const belowMd = useIsBelowMd();
  // B6: plays chart data (drives the dynamic chart height); B1 + D-464: category label
  // "#{position} {title}", single line, title truncated with ellipsis (prefix stays readable)
  const playsData = (data?.plays_per_song ?? []).map((p) => ({ name: ellipsizeTick(p.position, p.title, 150), Abspielungen: p.plays }));
  // D-445: the plays chart row order defines the order of both song charts; the partial
  // chart is sorted to match (via position); D-455: the title is part of the label only below md
  // (D-464: also there single-line with ellipsis)
  const playsOrder = (data?.plays_per_song ?? []).map((p) => p.position);
  const partialPlaysData = (data?.partial_plays_per_song ?? [])
    .map((p) => ({ name: belowMd ? ellipsizeTick(p.position, p.title, 150) : `#${p.position}`, Teilweise: p.plays, position: p.position }))
    .sort((a, b) => playsOrder.indexOf(a.position) - playsOrder.indexOf(b.position));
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
              <XAxis dataKey="name" stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <YAxis allowDecimals={false} stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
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
              <XAxis dataKey="Tag" stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <YAxis allowDecimals={false} stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <Tooltip />
              <Bar dataKey="Zugaben" fill="#6366f1" isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
      {/* D-445 + D-464: from md the two song charts sit side by side; the grid columns are
          unequal (song-charts-grid in index.css) so the plays plot area is exactly 15%
          wider than the partial-plays plot area (YAxis 150 vs 48 compensated); below md
          stacked full-width as before; identical row order in both charts */}
      <div className="song-charts-grid grid gap-2">
        {/* B6: horizontal bars with a category axis and a height that grows with the
            entry count, so every song title stays fully readable */}
        <div style={{ height: Math.max(160, 56 + playsData.length * 30) }} data-testid={`${prefix}-plays`}>
          <h3 className="mb-1 text-sm font-semibold">Plays je Song</h3>
          <div style={{ height: "calc(100% - 1.5rem)" }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart layout="vertical" data={playsData}>
                <XAxis type="number" allowDecimals={false} stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
                <YAxis type="category" dataKey="name" width={150} interval={0} stroke="var(--chart-axis)" tick={{ fontSize: 12, fill: "var(--chart-tick)" }} />
                <Tooltip />
                <Bar dataKey="Abspielungen" fill="#f59e0b" isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
        {/* E2 + D-445 + D-455: partially played songs - same representation; category labels
            show the title only below md, from md only "#{position}" with width <= 48px;
            rows in the plays chart's order */}
        <div style={{ height: Math.max(160, 56 + partialPlaysData.length * 30) }} data-testid={`${prefix}-partial-plays`}>
          <h3 className="mb-1 text-sm font-semibold">Partial-Plays je Song</h3>
          <div style={{ height: "calc(100% - 1.5rem)" }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart layout="vertical" data={partialPlaysData}>
                <XAxis type="number" allowDecimals={false} stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
                <YAxis type="category" dataKey="name" width={belowMd ? 150 : 48} interval={0} stroke="var(--chart-axis)" tick={{ fontSize: 12, fill: "var(--chart-tick)" }} />
                <Tooltip />
                <Bar dataKey="Teilweise" fill="#38bdf8" isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>
    </div>
  );
}
