"""Validation chain tests (ANF-002, ANF-005, ANF-011, ANF-016, ANF-020, ANF-033, ANF-035, ANF-036)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import EventConfig, Song, SunriseTime, UserEventState
from app.services import budget
from app.services.validation_chain import ChainContext, ChainViolation, duplicate_in_playlist, run_chain
from app.timeutil import to_iso


def _ctx(db, event, user, duration_ms=180_000, duplicate=False, now=None):
    cfg = db.get(EventConfig, event.id)
    state = budget.ensure_state(db, event, cfg, user.id, 1)
    return ChainContext(
        event=event, config=cfg, state=state,
        track_duration_ms=duration_ms, duplicate=duplicate,
        now=now or datetime.now(timezone.utc),
    )


def test_happy_path_passes(db, event, user):
    ctx = _ctx(db, event, user)
    assert run_chain(db, ctx) == []


def test_event_window_before_start(db, event, user):
    now = datetime.now(timezone.utc) - timedelta(hours=2)  # before start_ts
    ctx = _ctx(db, event, user, now=now)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "event_window"
    assert exc.value.status == 403


def test_event_window_after_end(db, event, user):
    now = datetime.now(timezone.utc) + timedelta(days=3)
    ctx = _ctx(db, event, user, now=now)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "event_window"


def test_latest_add_time_exceeded(db, event, user):
    event.latest_add_time = to_iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    db.commit()
    ctx = _ctx(db, event, user)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "latest_add_time"
    assert exc.value.status == 403


def test_latest_add_time_null_allows(db, event, user):
    assert event.latest_add_time is None
    ctx = _ctx(db, event, user)
    run_chain(db, ctx)  # no violation


def test_add_after_sunrise_blocks(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.add_after_sunrise = 1
    db.commit()
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    db.add(SunriseTime(event_id=event.id, day_index=1, sunrise_ts=to_iso(future), source="local"))
    db.commit()
    ctx = _ctx(db, event, user)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "add_after_sunrise"
    # override allowed for steps 2..7 (ANF-036)
    fired = run_chain(db, ctx, overrides={"add_after_sunrise"})
    assert fired == ["add_after_sunrise"]


def test_gaming_required_blocks(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    db.commit()
    ctx = _ctx(db, event, user)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "gaming_required"
    ctx.state.gaming_done = 1
    run_chain(db, ctx)


def test_duplicate_rejected_422(db, event, user):
    db.add(Song(event_id=event.id, spotify_track_id="dup1", title="T", artist="A", duration_ms=1000, added_by_user_id=user.id, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=0))
    db.commit()
    assert duplicate_in_playlist(db, event.id, "dup1")
    ctx = _ctx(db, event, user, duplicate=True)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "duplicate"
    assert exc.value.status == 422


def test_max_song_min_rejected_422(db, event, user):
    ctx = _ctx(db, event, user, duration_ms=(8 + 1) * 60_000)  # max_song_min = 8
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "max_song_min"
    assert exc.value.status == 422
    assert exc.value.details["duration_ms"] == 9 * 60_000


def test_budget_rejected_422_with_details(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.max_song_min = 20  # isolate the budget step (chain order, ANF-036)
    db.commit()
    ctx = _ctx(db, event, user, duration_ms=(10 * 60 + 1) * 1000)  # budget is 10 min
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "budget"
    assert exc.value.status == 422
    assert exc.value.details["budget_remaining_sec"] == 600


def test_chain_order_is_fixed(db, event, user):
    # multiple violations at once -> event_window fires first
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    db.commit()
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    ctx = _ctx(db, event, user, duration_ms=99 * 60_000, duplicate=True, now=now)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, ctx)
    assert exc.value.step == "event_window"  # step 1 before all others (ANF-036)


def test_event_window_not_overridable(db, event, user):
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    ctx = _ctx(db, event, user, now=now)
    with pytest.raises(ChainViolation):
        run_chain(db, ctx, overrides={"event_window", "budget", "max_song_min"})


def test_privileged_add_skips_gaming_and_budget(db, event, user):
    # privileged songs carry no user state: gaming_required and budget must not fire,
    # but duplicate and max_song_min still apply (duplicates stay overridable)
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    cfg.max_song_min = 20
    db.commit()
    ctx = ChainContext(
        event=event, config=cfg, state=None,
        track_duration_ms=15 * 60_000, duplicate=False,
    )
    assert run_chain(db, ctx) == []
    dup = ChainContext(event=event, config=cfg, state=None, track_duration_ms=1000, duplicate=True)
    with pytest.raises(ChainViolation) as exc:
        run_chain(db, dup)
    assert exc.value.step == "duplicate"
    assert run_chain(db, dup, overrides={"duplicate"}) == ["duplicate"]


def test_admin_override_of_gaming_and_budget(db, event, user):
    cfg = db.get(EventConfig, event.id)
    cfg.gaming_required = 1
    cfg.max_song_min = 20
    db.commit()
    ctx = _ctx(db, event, user, duration_ms=(10 * 60 + 1) * 1000)
    with pytest.raises(ChainViolation):
        run_chain(db, ctx)
    fired = run_chain(db, ctx, overrides={"gaming_required", "budget"})
    assert sorted(fired) == ["budget", "gaming_required"]


async def test_sync_playlist_picks_up_external_changes(db, event, user):
    from app.models import Song
    from app.services.playlist import renumber_positions, sync_playlist_from_spotify
    from app.timeutil import to_iso
    from datetime import datetime, timezone

    # existing db song that was removed externally + one that moved
    db.add(Song(event_id=event.id, spotify_track_id="gone", title="Weg", artist="A", duration_ms=1000, added_by_user_id=user.id, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1))
    db.add(Song(event_id=event.id, spotify_track_id="moved", title="Um", artist="B", duration_ms=1000, added_by_user_id=None, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=2))
    db.commit()

    class FakeClient:
        async def get_playlist_items(self, pid, token, offset=0, limit=100):
            return {
                "total": 2,
                "next": None,
                "items": [
                    {"track": {"id": "new1", "name": "Neu", "artists": [{"name": "X"}], "duration_ms": 5000, "album": {"images": []}}},
                    {"track": {"id": "moved", "name": "Um", "artists": [{"name": "B"}], "duration_ms": 1000, "album": {"images": []}}},
                ],
            }

    result = await sync_playlist_from_spotify(db, FakeClient(), event, "tok")
    assert result["synced"] is True and result["added"] == 1 and result["removed"] == 1
    from sqlalchemy import select

    songs = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)).scalars().all()
    assert [s.spotify_track_id for s in songs] == ["new1", "moved"]  # external order
    assert [s.position_in_playlist for s in songs] == [1, 2]  # consecutive, no duplicates
    assert songs[0].added_by_user_id is None  # new song without assignment


def test_renumber_positions(db, event, user):
    from app.models import Song
    from app.services.playlist import renumber_positions
    from app.timeutil import to_iso
    from datetime import datetime, timezone

    now = to_iso(datetime.now(timezone.utc))
    for i, pos in enumerate([5, 5, 9]):
        db.add(Song(event_id=event.id, spotify_track_id=f"t{i}", title="t", artist="a", duration_ms=1, added_by_user_id=None, added_at=now, position_in_playlist=pos))
    db.commit()
    renumber_positions(db, event.id)
    from sqlalchemy import select

    songs = db.execute(select(Song).where(Song.event_id == event.id).order_by(Song.position_in_playlist)).scalars().all()
    assert [s.position_in_playlist for s in songs] == [1, 2, 3]


async def test_sync_empty_read_never_wipes_db(db, event, user):
    # a 200 response with an empty/unparsed tracks object must NOT delete DB songs
    from app.models import Song
    from app.services.playlist import sync_playlist_from_spotify
    from app.timeutil import to_iso
    from datetime import datetime, timezone
    from sqlalchemy import select

    db.add(Song(event_id=event.id, spotify_track_id="keepme", title="Bleibt", artist="A", duration_ms=1000, added_by_user_id=user.id, added_at=to_iso(datetime.now(timezone.utc)), position_in_playlist=1))
    db.commit()

    class EmptyClient:
        async def get_playlist_items(self, pid, token, offset=0, limit=100):
            return {"total": 0, "next": None, "items": []}

    result = await sync_playlist_from_spotify(db, EmptyClient(), event, "tok")
    assert result["total"] == 0 and result["removed"] == 0
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    assert len(songs) == 1 and songs[0].spotify_track_id == "keepme"


async def test_sync_parses_track_id_from_uri_when_id_missing(db, event, user):
    # defensive parse: items whose track has no id but a spotify:track: uri
    from app.models import Song
    from app.services.playlist import sync_playlist_from_spotify
    from sqlalchemy import select

    class UriClient:
        async def get_playlist_items(self, pid, token, offset=0, limit=100):
            return {
                "total": 1,
                "next": None,
                "items": [{"track": {"id": None, "uri": "spotify:track:fromuri1", "name": "X", "artists": [], "duration_ms": 1, "album": {"images": []}}}],
            }

    result = await sync_playlist_from_spotify(db, UriClient(), event, "tok")
    assert result["total"] == 1 and result["added"] == 1
    songs = db.execute(select(Song).where(Song.event_id == event.id)).scalars().all()
    assert songs[0].spotify_track_id == "fromuri1"
