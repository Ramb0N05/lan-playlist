// D-630: unit check of the track_change SSE patch (frontend/src/lib/trackChange.ts) -
// run with plain Node (type stripping), wired into ui_dom_check.py so it runs in the
// ui-tests CI job. The new song identity (title/artist/track/song id, playing, position)
// is applied immediately from the event; the old song's live wave is reset.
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
}

if (failures > 0) {
  console.error(`${failures} failure(s)`);
  process.exit(1);
}
console.log("track_change_unit_check: all assertions passed");
