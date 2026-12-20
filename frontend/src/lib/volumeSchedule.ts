// Pure helpers of the volume schedule editor (lib): minute/percent mapping of the
// SVG viewBox (0 0 1440 100 - 1 unit = 1 minute / 1 percent), point validation and
// the linear interpolation with wrap-around over midnight (same semantics as the
// backend resolve_schedule_percent). Unit-tested in frontend/tests/volume_schedule_unit_check.mjs.

export const MINUTES_PER_DAY = 1440;

export interface SchedulePoint {
  minute: number; // 0..1439
  percent: number; // 0..100
}

export function clampPercent(p: number): number {
  return Math.max(0, Math.min(100, Math.round(p)));
}

export function clampMinute(m: number): number {
  return Math.max(0, Math.min(MINUTES_PER_DAY - 1, Math.round(m)));
}

// x pixel (0..width) -> minute of day 0..1439, snapped
export function snapMinute(xPixel: number, width: number): number {
  if (width <= 0) return 0;
  return clampMinute((xPixel / width) * MINUTES_PER_DAY);
}

export function minuteToX(minute: number, width: number): number {
  return (clampMinute(minute) / MINUTES_PER_DAY) * width;
}

export function xToMinute(x: number, width: number): number {
  return snapMinute(x, width);
}

// percent -> SVG y (0 at the top, 100 at the bottom of the height)
export function percentToY(percent: number, height: number): number {
  return height - (clampPercent(percent) / 100) * height;
}

export function yToPercent(y: number, height: number): number {
  if (height <= 0) return 0;
  return clampPercent(((height - y) / height) * 100);
}

export function sortPoints(points: SchedulePoint[]): SchedulePoint[] {
  return [...points].sort((a, b) => a.minute - b.minute);
}

// unique minutes, ranges 0..1439 / 0..100
export function validatePoints(points: SchedulePoint[]): boolean {
  const seen = new Set<number>();
  for (const p of points) {
    if (!Number.isInteger(p.minute) || p.minute < 0 || p.minute >= MINUTES_PER_DAY) return false;
    if (!Number.isInteger(p.percent) || p.percent < 0 || p.percent > 100) return false;
    if (seen.has(p.minute)) return false;
    seen.add(p.minute);
  }
  return true;
}

// linear interpolation between neighbouring sorted points, wrap-around over midnight
// (segment from the last to the first point runs over 1440); null without points
export function interpolatePercent(points: SchedulePoint[], minute: number): number | null {
  const pts = sortPoints(points);
  if (pts.length === 0) return null;
  if (pts.length === 1) return clampPercent(pts[0].percent);
  const m = ((Math.round(minute) % MINUTES_PER_DAY) + MINUTES_PER_DAY) % MINUTES_PER_DAY;
  const n = pts.length;
  for (let i = 0; i < n; i++) {
    const a = pts[i];
    const b = pts[(i + 1) % n];
    const start = a.minute;
    const end = i < n - 1 ? b.minute : b.minute + MINUTES_PER_DAY;
    const mm = m >= start ? m : m + MINUTES_PER_DAY;
    if (start <= mm && mm < end) {
      const span = end - start;
      if (span <= 0) return clampPercent(b.percent);
      const t = (mm - start) / span;
      return clampPercent(a.percent + t * (b.percent - a.percent));
    }
  }
  return clampPercent(pts[n - 1].percent);
}
