// D-630/D-634: patch built from a pushed "track_change" SSE event - the new song identity is
// applied to the cached public-status immediately, so the playhead switches within one
// push (the status refetch follows right after for queue/details/duration). The live
// waveform blocks of the OLD song are reset with the change. D-634: the record/analysis
// fields of the old song are reset to null as well - until the refetch arrives they must
// not keep showing the previous song's record mode/status/tonality/BPM/energy.
export interface TrackChangeEvent {
  title?: string | null;
  artist?: string | null;
  playing?: boolean;
  position_ms?: number | null;
  spotify_track_id?: string | null;
  song_id?: number | null;
  observed_at?: string | null;
}

export function trackChangePatch(ev: TrackChangeEvent): Record<string, unknown> {
  const patch: Record<string, unknown> = {
    waveform_live: {},
    waveform_blocks_collected: 0,
    waveform_flags: null,
    waveform_record_mode: null, // D-634: no stale record mode of the old song
    waveform_recording_status: null, // D-634: no stale row status of the old song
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
