// D-630: patch built from a pushed "track_change" SSE event - the new song identity is
// applied to the cached public-status immediately, so the playhead switches within one
// push (the status refetch follows right after for queue/details/duration). The live
// waveform blocks of the OLD song are reset with the change.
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
