"""D-506: SSE hub for live status events (position + waveform block deltas).

GET /api/public/status/stream (in routes/public.py) registers one asyncio.Queue per
open connection together with its event loop. The heartbeat handler (routes/device.py,
running in a worker thread) publishes events thread-safely via call_soon_threadsafe.
The stream is public-readable inside the LAN like /api/public/status (R-02: LAN-only,
no auth change). A ping comment line goes out at least every SSE_PING_SEC seconds so
proxies/clients keep the connection open.
"""

from __future__ import annotations

import asyncio
import json
import threading

SSE_PING_SEC = 15.0

_lock = threading.Lock()
# (queue, event loop) per open connection
_subscribers: set[tuple[asyncio.Queue, asyncio.AbstractEventLoop]] = set()


def format_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def subscribe(loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue()
    with _lock:
        _subscribers.add((q, loop))
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    with _lock:
        _subscribers.discard(next((s for s in _subscribers if s[0] is q), (q, None)))


def publish(event: str, data: dict) -> None:
    """Thread-safe publish to all open connections (called from the sync heartbeat
    handler thread); each consumer queue is fed via its own event loop."""
    payload = format_event(event, data)
    with _lock:
        subs = list(_subscribers)
    for q, loop in subs:
        try:
            loop.call_soon_threadsafe(q.put_nowait, payload)
        except Exception:
            pass  # connection already gone - cleaned up on its generator exit
