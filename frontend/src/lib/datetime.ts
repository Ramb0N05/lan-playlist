// D-475 (aendert D-465, verallgemeinert): exactly one shared helper for every combined
// date+time display in the UI - date and time joined by exactly one space (no comma),
// seconds kept as produced by toLocaleTimeString. Time-only and date-only displays are
// not affected and keep their own toLocale* calls.
export function formatDateTime(value: string | number | Date): string {
  const d = new Date(value);
  return `${d.toLocaleDateString("de-DE")} ${d.toLocaleTimeString("de-DE")}`;
}
