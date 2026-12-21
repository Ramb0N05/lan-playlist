// D-630/D-634/D-636: patch built from a pushed "track_change" SSE event - the new song identity
// is applied to the cached public-status immediately, so the playhead switches within one
// push (the status refetch follows right after for queue/details/duration). The live
// waveform blocks of the OLD song are reset with the change. D-634: the record/analysis
// fields of the old song are reset to null as well - until the refetch arrives they must
// not keep showing the previous song's record mode/status/tonality/BPM/energy. D-636: when
// the event carries the NEW song's record mode / row status (backend does since 0.44.4),
// those values are applied instead of null, so the new song is marked as recording right
// away and no stale poll answer can restore the old song's fields over them.
export interface TrackChangeEvent {
  title?: string | null;
  artist?: string | null;
  playing?: boolean;
  position_ms?: number | null;
  spotify_track_id?: string | null;
  song_id?: number | null;
  observed_at?: string | null;
  waveform_record_mode?: string | null; // D-636: record mode of the NEW song (absent on old backends)
  waveform_recording_status?: string | null; // D-636: row status of the NEW song (absent on old backends)
}

export function trackChangePatch(ev: TrackChangeEvent): Record<string, unknown> {
  const patch: Record<string, unknown> = {
    waveform_live: {},
    waveform_blocks_collected: 0,
    waveform_flags: null,
    // D-634/D-636: no stale record mode of the old song - the event's own value (new song)
    // when present, else null until the refetch arrives
    waveform_record_mode: ev.waveform_record_mode !== undefined ? (ev.waveform_record_mode ?? null) : null,
    waveform_recording_status: ev.waveform_recording_status !== undefined ? (ev.waveform_recording_status ?? null) : null,
    waveform_key: null, // D-634: no stale tonality of the old song
    waveform_bpm: null, // D-634: no stale BPM of the old song
    waveform_energy: null, // D-634: no stale energy of the old song
  };
  if (ev.title != null) patch.title = ev.title;
  if (ev.artist != null) patch.artist = ev.artist;
  if (ev.spotify_track_id !== undefined) patch.spotify_track_id = ev.spotify_track_id ?? null;
  if (ev.song_id !== undefined) patch.song_id = ev.song_id ?? null;
  if (typeof ev.playing === "boolean") {
    patch.is_playing = ev.playing;
    patch.paused = !ev.playing;
  }
  if (typeof ev.position_ms === "number") {
    patch.position_ms = ev.position_ms;
    patch.progress_ms = ev.position_ms;
  }
  if (ev.observed_at) patch.observed_at = ev.observed_at;
  return patch;
}
