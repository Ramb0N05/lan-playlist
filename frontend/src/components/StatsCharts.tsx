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
  // B6: plays chart data (drives the dynamic chart height); B1: category label "#{position} {title}"
  const playsData = (data?.plays_per_song ?? []).map((p) => ({ name: `#${p.position} ${p.title}`, Abspielungen: p.plays }));
  // D-445: the plays chart row order defines the order of both song charts; the partial
  // chart is sorted to match (via position); D-455: the title is part of the label only below md
  const playsOrder = (data?.plays_per_song ?? []).map((p) => p.position);
  const partialPlaysData = (data?.partial_plays_per_song ?? [])
    .map((p) => ({ name: belowMd ? `#${p.position} ${p.title}` : `#${p.position}`, Teilweise: p.plays, position: p.position }))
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
      {/* D-445: from md the two song charts sit side by side in two equal-width columns
          (same chart content width), below md stacked as before; identical row order in
          both charts (the plays order, matched via position) */}
      <div className="grid gap-2 md:grid-cols-2">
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
