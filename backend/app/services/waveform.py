"""D-453: per-song waveform from Spotify GET /v1/audio-analysis/{track_id}.

The raw analysis (several hundred KB) is never stored: the segments are spread
over BUCKET_COUNT buckets across the track duration, each bucket keeps the
maximum loudness of the overlapping segments (dB), the track is min-max
normalized to 0..255 and stored as a compact JSON array of ints.

Retry policy: a failed/empty fetch is stored as status "failed" and retried at
the earliest 24 h later (last_attempt_at). An active quota cooldown or local
throttle postpones the fetch cleanly WITHOUT marking it failed (no 24 h lock).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..timeutil import parse_iso, to_iso

logger = logging.getLogger(__name__)

BUCKET_COUNT = 300
RETRY_LOCK_SEC = 24 * 3600  # failed fetches retry at the earliest 24 h later


def compute_buckets(segments: list, duration_ms: float | None, bucket_count: int = BUCKET_COUNT) -> list[int] | None:
    """Bucket the audio-analysis segments into `bucket_count` loudness values 0..255.

    Bucket i covers [i*bucket_s, (i+1)*bucket_s) of the track; its value is the
    maximum loudness (dB) of the segments overlapping it. Buckets without any
    overlapping segment get the track minimum. Min-max normalized per track and
    quantized to ints 0..255. None when no segment has a loudness or the duration
    is unknown."""
    if not duration_ms or duration_ms <= 0 or not segments:
        return None
    total_s = float(duration_ms) / 1000.0
    bucket_s = total_s / bucket_count
    vals: list[float | None] = [None] * bucket_count
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        loud = seg.get("loudness")
        if not isinstance(loud, (int, float)) or isinstance(loud, bool):
            continue
        start = float(seg.get("start") or 0.0)
        end = start + max(0.0, float(seg.get("duration") or 0.0))
        i0 = max(0, min(bucket_count - 1, int(start / bucket_s)))
        i1 = max(i0, min(bucket_count - 1, int((max(end, start + 1e-9) - 1e-9) / bucket_s)))
        for i in range(i0, i1 + 1):
            cur = vals[i]
            vals[i] = float(loud) if cur is None else max(cur, float(loud))
    present = [v for v in vals if v is not None]
    if not present:
        return None
    lo, hi = min(present), max(present)
    span = hi - lo
    out = []
    for v in vals:
        v = lo if v is None else v
        out.append(0 if span == 0 else int(round((v - lo) / span * 255)))
    return out


def _track_duration_ms(db: Session, track_id: str, segments: list) -> float | None:
    """Duration chain: Song row -> TrackCache -> last segment end; None when unknown."""
    from ..models import Song, TrackCache

    song = db.execute(select(Song).where(Song.spotify_track_id == track_id)).scalars().first()
    if song is not None and song.duration_ms:
        return float(song.duration_ms)
    cache = db.get(TrackCache, track_id)
    if cache is not None and cache.duration_ms:
        return float(cache.duration_ms)
    end = 0.0
    for seg in segments:
        if isinstance(seg, dict):
            end = max(end, float(seg.get("start") or 0.0) + float(seg.get("duration") or 0.0))
    return end * 1000.0 if end > 0 else None


async def fetch_and_store_waveform(db: Session, spotify_client, track_id: str, token: str, now: datetime | None = None) -> object | None:
    """Fetch the audio analysis of a track and store the compact buckets (D-453).

    Skips when a finished ("ok") waveform already exists or a failed attempt is still
    inside the 24 h retry lock. Quota cooldowns/throttles postpone cleanly (return
    None, no failed row). Never raises. Returns the TrackWaveform row or None."""
    from ..models import TrackWaveform
    from ..spotify.client import ForbiddenError, QuotaActiveError, QuotaExceededError, ThrottleActiveError

    now = now or datetime.now(timezone.utc)
    row = db.get(TrackWaveform, track_id)
    if row is not None:
        if row.status == "ok":
            return row
        if row.last_attempt_at:
            try:
                if (now - parse_iso(row.last_attempt_at)).total_seconds() < RETRY_LOCK_SEC:
                    return row  # retry lock active
            except Exception:
                pass
    try:
        analysis = await spotify_client.get_audio_analysis(track_id, token)
    except (QuotaActiveError, QuotaExceededError, ThrottleActiveError) as exc:
        # cooldown/throttle: postpone cleanly, do NOT mark failed (no 24 h lock)
        logger.info("waveform fetch postponed for %s (cooldown/throttle %s)", track_id, getattr(exc, "family", "?"))
        return None
    except ForbiddenError:
        # D-469: permanent 403 (e.g. audio-analysis without extended quota) - stored as
        # failed with the 24 h retry lock, logged, no crash, no spam; the call itself was
        # already counted via metrics (family audio_analysis) inside _request
        logger.warning("waveform analysis forbidden (403) for %s - stored as failed with 24 h retry lock", track_id)
        analysis = None
    except Exception as exc:
        logger.warning("waveform analysis fetch failed for %s: %s", track_id, exc)
        analysis = None
    segments = (analysis or {}).get("segments") or [] if isinstance(analysis, dict) else []
    buckets = compute_buckets(segments, _track_duration_ms(db, track_id, segments)) if analysis is not None else None
    status = "ok" if buckets is not None else "failed"
    if status == "ok":
        logger.info("waveform stored for %s (%d buckets)", track_id, len(buckets))  # D-469: success is visible in the backend log
    buckets_json = json.dumps(buckets) if buckets is not None else "[]"
    if row is None:
        row = TrackWaveform(
            spotify_track_id=track_id,
            buckets=buckets_json,
            status=status,
            last_attempt_at=to_iso(now),
            created_at=to_iso(now),
        )
        db.add(row)
    else:
        row.buckets = buckets_json
        row.status = status
        row.last_attempt_at = to_iso(now)
    db.flush()
    return row
