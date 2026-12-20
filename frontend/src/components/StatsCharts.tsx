// E7: shared chart block for the public home (prefix "chart-public") and the
// monitoring page (prefix "chart-monitoring") - both read the same data source
// (/api/public/stats/charts) and render exact copies: users, days, plays per song
// (vertical bars, dynamic height), partial plays per song.
import { useEffect, useState } from "react";
import { Bar, BarChart, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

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
// label width; the "#{position}" prefix always stays fully readable (~0.6 * fontSize per char).
// R6: removed songs have no position - their prefix is the ENTFERNT marker instead
function ellipsizeTick(position: number | null, title: string, maxWidthPx: number, removed?: boolean): string {
  const prefix = removed || position == null ? "ENTFERNT" : `#${position}`;
  const full = `${prefix} ${title}`;
  const maxChars = Math.max(prefix.length + 2, Math.floor(maxWidthPx / 7.2));
  if (full.length <= maxChars) return full;
  const keep = Math.max(1, maxChars - prefix.length - 2);
  return `${prefix} ${title.slice(0, keep).trimEnd()}\u2026`;
}

export interface StatsChartData {
  per_user: { name: string; songs: number; minutes: number }[];
  adds_per_day: { day: string; count: number }[];
  plays_per_song: { title: string; plays: number; position: number | null; removed?: boolean }[]; // B1: position for the category labels; R6: null + removed for ENTFERNT songs
  partial_plays_per_song: { title: string; plays: number; position: number | null; removed?: boolean }[]; // E2: partially played songs
}

// R6: bar fill per entry - removed songs gray, active songs in the chart color
const REMOVED_BAR_FILL = "#6b7280"; // neutral gray
const barFill = (entry: { removed?: boolean }, activeFill: string) => (entry.removed ? REMOVED_BAR_FILL : activeFill);

// R6: plays + partial-plays song charts shared by the public StatsCharts and the admin
// StatsAdmin - removed songs render with the ENTFERNT label (no position number) and gray bars
// R6: plays + partial-plays song charts shared by the public StatsCharts and the admin
// StatsAdmin - removed songs render with the ENTFERNT label (no position number) and gray bars
export function SongPlaysCharts({ data, prefix }: { data: StatsChartData | undefined; prefix: string }) {
  // D-455: below md the partial-plays labels show the title like the plays chart;
  // from md only "#{position}" (R6: "ENTFERNT" for removed) with a reserved label width of at most 48px
  const belowMd = useIsBelowMd();
  // B6: plays chart data (drives the dynamic chart height); B1 + D-464: category label
  // "#{position} {title}" (R6: "ENTFERNT {title}" without position), single line, title
  // truncated with ellipsis (prefix stays readable)
  const playsData = (data?.plays_per_song ?? []).map((p) => ({
    name: ellipsizeTick(p.position, p.title, 150, p.removed),
    Abspielungen: p.plays,
    removed: p.removed === true,
  }));
  // D-445: the plays chart row order defines the order of both song charts; the partial
  // chart is sorted to match (via a position/title key that also covers removed entries
  // with null position); D-455: the title is part of the label only below md
  // (D-464: also there single-line with ellipsis)
  const rowKey = (p: { position: number | null; title: string }) => `${p.position ?? "x"}:${p.title}`;
  const playsOrder = (data?.plays_per_song ?? []).map(rowKey);
  const partialPlaysData = (data?.partial_plays_per_song ?? [])
    .map((p) => ({
      name: belowMd ? ellipsizeTick(p.position, p.title, 150, p.removed) : p.removed || p.position == null ? "ENTFERNT" : `#${p.position}`,
      Teilweise: p.plays,
      removed: p.removed === true,
      key: rowKey(p),
    }))
    .sort((a, b) => playsOrder.indexOf(a.key) - playsOrder.indexOf(b.key));
  return (
    // D-445 + D-464: from md the two song charts sit side by side; the grid columns are
    // unequal (song-charts-grid in index.css) so the plays plot area is exactly 15%
    // wider than the partial-plays plot area (YAxis 150 vs 48 compensated); below md
    // stacked full-width as before; identical row order in both charts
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
              {/* R6: gray bars for removed songs (ENTFERNT), amber for active */}
              <Bar dataKey="Abspielungen" isAnimationActive={false}>
                {playsData.map((e, i) => (
                  <Cell key={i} fill={barFill(e, "#f59e0b")} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
      {/* E2 + D-445 + D-455: partially played songs - same representation; category labels
          show the title only below md, from md only "#{position}" (R6: "ENTFERNT") with
          width <= 48px; rows in the plays chart's order */}
      <div style={{ height: Math.max(160, 56 + partialPlaysData.length * 30) }} data-testid={`${prefix}-partial-plays`}>
        <h3 className="mb-1 text-sm font-semibold">Partial-Plays je Song</h3>
        <div style={{ height: "calc(100% - 1.5rem)" }}>
          <ResponsiveContainer width="100%" height="100%">
            <BarChart layout="vertical" data={partialPlaysData}>
              <XAxis type="number" allowDecimals={false} stroke="var(--chart-axis)" tick={{ fill: "var(--chart-tick)" }} />
              <YAxis type="category" dataKey="name" width={belowMd ? 150 : 48} interval={0} stroke="var(--chart-axis)" tick={{ fontSize: 12, fill: "var(--chart-tick)" }} />
              <Tooltip />
              {/* R6: gray bars for removed songs (ENTFERNT), sky for active */}
              <Bar dataKey="Teilweise" isAnimationActive={false}>
                {partialPlaysData.map((e, i) => (
                  <Cell key={i} fill={barFill(e, "#38bdf8")} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
    </div>
  );
}

export function StatsCharts({ data, prefix }: { data: StatsChartData | undefined; prefix: string }) {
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
      <SongPlaysCharts data={data} prefix={prefix} />
    </div>
  );
}
