// D-443: exactly one shared value->label map for the reset mode - used by the
// EventAdmin dropdown (testid sunrise-source) and by all three reset-date displays
// (Public Home, UserView, MonitoringAdmin) so the label text is always identical.
export interface ResetModeOption {
  value: string;
  label: string;
}

// labels carry no internal value in parentheses ("(Mars Modus)" stays as a descriptive suffix)
export const RESET_MODE_OPTIONS: ResetModeOption[] = [
  { value: "fixed", label: "Bürokratenmodus" },
  { value: "mars", label: "Marsaufgang" },
  { value: "kad_mars", label: "Nachts ist es kälter als Draußen (Mars Modus)" },
  { value: "kad_sun", label: "Nachts ist es kälter als Draußen" },
  { value: "sunrise", label: "Sonnenaufgang" },
].sort((a, b) => (a.label < b.label ? -1 : a.label > b.label ? 1 : 0));

export function resetModeLabel(value: string | null | undefined): string {
  return RESET_MODE_OPTIONS.find((o) => o.value === value)?.label ?? "Sonnenaufgang";
}
