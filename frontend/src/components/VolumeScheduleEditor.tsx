// Interactive volume schedule editor: SVG graph (viewBox 0 0 1440 100, 1 unit = 1 minute /
// 1 percent), draggable points, click on the empty area adds a point, double click on a
// point deletes it. Changes are debounced (500 ms) and persisted via
// PUT /api/admin/events/{eventId}/volume-schedule; initial load via GET.
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import {
  MINUTES_PER_DAY,
  clampPercent,
  interpolatePercent,
  minuteToX,
  percentToY,
  snapMinute,
  sortPoints,
  validatePoints,
  yToPercent,
  type SchedulePoint,
} from "../lib/volumeSchedule";

const WIDTH = MINUTES_PER_DAY; // viewBox units
const HEIGHT = 100;
const SAVE_DEBOUNCE_MS = 500;

export function VolumeScheduleEditor({ eventId }: { eventId: number }) {
  const queryClient = useQueryClient();
  const query = useQuery<{ points: SchedulePoint[] }>({
    queryKey: ["volume-schedule", eventId],
    queryFn: () => api.get(`/api/admin/events/${eventId}/volume-schedule`),
  });
  const [points, setPoints] = useState<SchedulePoint[]>([]);
  const pointsRef = useRef<SchedulePoint[]>([]);
  useEffect(() => {
    if (query.data) {
      const sorted = sortPoints(query.data.points);
      pointsRef.current = sorted;
      setPoints(sorted);
    }
  }, [query.data]);

  const commitPoints = (next: SchedulePoint[]) => {
    pointsRef.current = next;
    setPoints(next);
    scheduleSave(next);
  };

  const save = useMutation({
    mutationFn: (pts: SchedulePoint[]) =>
      api.put(`/api/admin/events/${eventId}/volume-schedule`, { points: sortPoints(pts).map((p) => ({ minute: p.minute, percent: p.percent })) }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["volume-schedule", eventId] }),
  });

  const saveTimerRef = useRef<number | undefined>(undefined);
  const scheduleSave = (pts: SchedulePoint[]) => {
    if (saveTimerRef.current !== undefined) window.clearTimeout(saveTimerRef.current);
    saveTimerRef.current = window.setTimeout(() => save.mutate(pts), SAVE_DEBOUNCE_MS);
  };
  useEffect(() => () => {
    if (saveTimerRef.current !== undefined) window.clearTimeout(saveTimerRef.current);
  }, []);

  const svgRef = useRef<SVGSVGElement | null>(null);
  const dragRef = useRef<number | null>(null); // minute of the dragged point
  const draggedRef = useRef(false);

  const toViewBox = (e: { clientX: number; clientY: number }) => {
    const svg = svgRef.current;
    if (!svg) return { x: 0, y: 0 };
    const rect = svg.getBoundingClientRect();
    return {
      x: ((e.clientX - rect.left) / rect.width) * WIDTH,
      y: ((e.clientY - rect.top) / rect.height) * HEIGHT,
    };
  };

  const handlePointerDown = (e: React.PointerEvent, minute: number) => {
    e.stopPropagation();
    dragRef.current = minute;
    draggedRef.current = false;
    try {
      (e.target as Element).setPointerCapture?.(e.pointerId);
    } catch {
      // synthetic events have no active pointer - drag still works via svg-level pointermove
    }
  };

  const handlePointerMove = (e: React.PointerEvent) => {
    if (dragRef.current === null) return;
    draggedRef.current = true;
    const { x, y } = toViewBox(e);
    const m = snapMinute(x, WIDTH);
    const p = clampPercent(yToPercent(y, HEIGHT));
    const from = dragRef.current;
    commitPoints(pointsRef.current.map((pt) => (pt.minute === from ? { minute: m, percent: p } : pt)));
    dragRef.current = m;
  };

  const handlePointerUp = () => {
    dragRef.current = null;
  };

  const handleSvgClick = (e: React.MouseEvent) => {
    if (draggedRef.current) {
      draggedRef.current = false;
      return;
    }
    const { x, y } = toViewBox(e);
    let minute = snapMinute(x, WIDTH);
    const current = pointsRef.current;
    if (current.length >= MINUTES_PER_DAY) return;
    if (current.some((pt) => pt.minute === minute)) {
      // conflict: next free minute (wrap-around)
      const used = new Set(current.map((pt) => pt.minute));
      let candidate = minute;
      for (let i = 0; i < MINUTES_PER_DAY; i++) {
        candidate = (minute + i) % MINUTES_PER_DAY;
        if (!used.has(candidate)) break;
      }
      if (used.has(candidate)) return;
      minute = candidate;
    }
    const next = sortPoints([...current, { minute, percent: clampPercent(yToPercent(y, HEIGHT)) }]);
    if (!validatePoints(next)) return;
    commitPoints(next);
  };

  const handlePointDoubleClick = (e: React.MouseEvent, minute: number) => {
    e.stopPropagation();
    commitPoints(pointsRef.current.filter((pt) => pt.minute !== minute));
  };

  // curve polyline incl. the wrap-around segment (last point -> first point of the next day)
  const sorted = sortPoints(points);
  const linePoints = sorted.map((pt) => `${minuteToX(pt.minute, WIDTH)},${percentToY(pt.percent, HEIGHT)}`);
  if (sorted.length > 1) {
    linePoints.push(`${minuteToX(sorted[0].minute + MINUTES_PER_DAY, WIDTH)},${percentToY(sorted[0].percent, HEIGHT)}`);
  }

  return (
    <div data-testid="volume-schedule-editor" className="md:col-span-2">
      <svg
        ref={svgRef}
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        className="h-40 w-full rounded border border-neutral-700 bg-neutral-950"
        onClick={handleSvgClick}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        role="img"
      >
        {/* x-axis hour ticks 0,2,4,...22 */}
        {Array.from({ length: 12 }, (_, i) => i * 2).map((h) => (
          <g key={h}>
            <line x1={minuteToX(h * 60, WIDTH)} y1={HEIGHT} x2={minuteToX(h * 60, WIDTH)} y2={HEIGHT - 4} stroke="#525252" strokeWidth={0.5} />
            <text x={minuteToX(h * 60, WIDTH)} y={HEIGHT - 6} fill="#a3a3a3" fontSize={5} textAnchor="middle">
              {h}
            </text>
          </g>
        ))}
        {/* y-axis 0/50/100 */}
        {[0, 50, 100].map((p) => (
          <g key={p}>
            <line x1={0} y1={percentToY(p, HEIGHT)} x2={WIDTH} y2={percentToY(p, HEIGHT)} stroke="#262626" strokeWidth={0.5} />
            <text x={3} y={percentToY(p, HEIGHT) - 1.5} fill="#a3a3a3" fontSize={5}>
              {p}
            </text>
          </g>
        ))}
        {sorted.length > 0 && (
          <polyline points={linePoints.join(" ")} fill="none" stroke="#34d399" strokeWidth={1.5} />
        )}
        {sorted.map((pt) => (
          <circle
            key={pt.minute}
            cx={minuteToX(pt.minute, WIDTH)}
            cy={percentToY(pt.percent, HEIGHT)}
            r={3}
            fill="#059669"
            stroke="#a7f3d0"
            strokeWidth={0.8}
            data-testid={`volume-schedule-point-${pt.minute}`}
            onPointerDown={(e) => handlePointerDown(e, pt.minute)}
            onDoubleClick={(e) => handlePointDoubleClick(e, pt.minute)}
            style={{ cursor: "grab" }}
          />
        ))}
      </svg>
      <div className="mt-1 text-xs text-neutral-500">
        {points.length} Punkt(e) · Klick fügt einen Punkt hinzu, Doppelklick löscht ihn, Ziehen verschiebt ihn · {interpolatePercent(points, 0) !== null ? "Zeitplan aktiv" : "noch keine Punkte"}
      </div>
    </div>
  );
}
