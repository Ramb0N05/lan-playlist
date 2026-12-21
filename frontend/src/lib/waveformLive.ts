// D-629: a recording is ACTIVE for the current song whenever the backend reports a
// record mode (waveform_record_mode != null) - independent of the row status
// ("growing" only missed the placeholder while the status was still null/"partial").
// A complete row (mode null) never counts as recording.
export function isRecordingActive(
  current: { waveform_record_mode?: string | null } | null | undefined,
): boolean {
  return !!current && current.waveform_record_mode != null;
}
