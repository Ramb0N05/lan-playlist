// D-630/D-634: unit check of the track_change SSE patch (frontend/src/lib/trackChange.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. The new song identity (title/artist/track/song id, playing, position)
// is applied immediately from the event; the old song's live wave AND its record/analysis
// fields are reset (D-634). D-632: the patch doubles as the D-509 guard content, so a
// stale poll answer merged with it keeps the NEW identity.
import { trackChangePatch } from "../src/lib/trackChange.ts";

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) {
    failures++;
    console.error("FAIL:", msg);
  }
};
const eq = (a, b, msg) => assert(JSON.stringify(a) === JSON.stringify(b), `${msg} (got ${JSON.stringify(a)}, want ${JSON.stringify(b)})`);

// 1) full event -> identity + position + playing applied, live wave reset
{
  const p = trackChangePatch({
    title: "Neues Lied", artist: "Andere", playing: true, position_ms: 120,
    spotify_track_id: "t9", song_id: 9, observed_at: "2026-12-21T12:00:00Z",
  });
  eq(p.title, "Neues Lied", "title applied");
  eq(p.artist, "Andere", "artist applied");
  eq(p.spotify_track_id, "t9", "track id applied");
  eq(p.song_id, 9, "song id applied");
  eq(p.is_playing, true, "playing applied");
  eq(p.paused, false, "paused derived");
  eq(p.position_ms, 120, "position applied");
  eq(p.progress_ms, 120, "progress mirrors position");
  eq(p.observed_at, "2026-12-21T12:00:00Z", "observed_at applied");
  eq(p.waveform_live, {}, "old live wave reset");
  eq(p.waveform_blocks_collected, 0, "blocks collected reset");
  eq(p.waveform_flags, null, "old flags reset");
  // D-634: record/analysis fields of the old song are reset to null as well
  eq(p.waveform_record_mode, null, "D-634: record mode reset");
  eq(p.waveform_recording_status, null, "D-634: recording status reset");
  eq(p.waveform_key, null, "D-634: tonality reset");
  eq(p.waveform_bpm, null, "D-634: BPM reset");
  eq(p.waveform_energy, null, "D-634: energy reset");
}

// 2) sparse event -> only the present fields are patched, null ids become null
{
  const p = trackChangePatch({ title: "Nur Titel", spotify_track_id: null, song_id: null, playing: false });
  eq(p.title, "Nur Titel", "title applied");
  eq(p.spotify_track_id, null, "null track id applied as null");
  eq(p.song_id, null, "null song id applied as null");
  eq(p.is_playing, false, "not playing");
  eq(p.paused, true, "paused when not playing");
  assert(!("position_ms" in p), "missing position not patched");
  assert(!("artist" in p), "missing artist not patched");
  eq(p.waveform_live, {}, "live wave reset even on sparse events");
  eq(p.waveform_record_mode, null, "D-634: record mode reset on sparse events");
  eq(p.waveform_recording_status, null, "D-634: recording status reset on sparse events");
}

// 3) D-632: the patch is merged into the SSE guard (lastSsePatch in liveStream.ts) - a
// stale poll answer (older observed_at) that the D-509 guard overlays with the patch
// must keep the NEW identity, not restore the old song
{
  const ev = { title: "Neues Lied", artist: "Andere", playing: true, position_ms: 120, spotify_track_id: "t9", song_id: 9, observed_at: "2026-12-21T12:00:00Z" };
  const patch = trackChangePatch(ev);
  const stalePollAnswer = { title: "Altes Lied", artist: "Alt", spotify_track_id: "t1", song_id: 1, observed_at: "2026-12-21T11:59:59Z" };
  const guarded = { ...stalePollAnswer, ...patch, observed_at: ev.observed_at }; // guard merge semantics of liveStream.ts
  eq(guarded.title, "Neues Lied", "D-632: guard keeps the new title over a stale poll answer");
  eq(guarded.spotify_track_id, "t9", "D-632: guard keeps the new track id");
  eq(guarded.song_id, 9, "D-632: guard keeps the new song id");
  eq(guarded.observed_at, "2026-12-21T12:00:00Z", "D-632: guard keeps the newer observed_at");
}

// 4) D-636: the event carries the NEW song's record mode / row status (backend >= 0.44.4) -
// they are applied instead of null, so the new song is marked as recording immediately
{
  const p = trackChangePatch({
    title: "Neues Lied", spotify_track_id: "t9", playing: true,
    waveform_record_mode: "initial", waveform_recording_status: null,
  });
  eq(p.waveform_record_mode, "initial", "D-636: record mode of the NEW song applied from the event");
  eq(p.waveform_recording_status, null, "D-636: status of the NEW song (null) applied from the event");
}
// 5) D-636: a complete new song (mode None in the event) must NOT be marked as recording
{
  const p = trackChangePatch({ title: "Fertig", spotify_track_id: "t8", playing: true, waveform_record_mode: null, waveform_recording_status: "complete" });
  eq(p.waveform_record_mode, null, "D-636: complete new song -> record mode null");
  eq(p.waveform_recording_status, "complete", "D-636: complete new song -> status complete");
}
// 6) D-636 backwards compatible: old backends send no record fields -> D-634 reset to null
{
  const p = trackChangePatch({ title: "Alt-Backend", spotify_track_id: "t7", playing: true });
  eq(p.waveform_record_mode, null, "D-636/D-634: absent event field -> record mode reset to null");
  eq(p.waveform_recording_status, null, "D-636/D-634: absent event field -> status reset to null");
}

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("track_change_unit_check: all assertions passed");
