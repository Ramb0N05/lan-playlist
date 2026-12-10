"""Session cookies (ANF-122): HttpOnly, SameSite=Lax, 12 h lifetime, 60 min idle timeout.

Sessions are an in-memory store (single-container LAN app); the scheduler
purges expired sessions. Values configurable via env (NFR-007).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone


@dataclass
class SessionRecord:
    session_id: str
    user_id: int
    created_at: datetime
    last_seen: datetime


@dataclass
class SessionStore:
    sessions: dict[str, SessionRecord] = field(default_factory=dict)

    def create(self, user_id: int, lifetime_sec: int, now: datetime | None = None) -> SessionRecord:
        now = now or datetime.now(timezone.utc)
        record = SessionRecord(
            session_id=secrets.token_urlsafe(32),
            user_id=user_id,
            created_at=now,
            last_seen=now,
        )
        self.sessions[record.session_id] = record
        return record

    def get(self, session_id: str, lifetime_sec: int, idle_timeout_sec: int, now: datetime | None = None) -> SessionRecord | None:
        now = now or datetime.now(timezone.utc)
        record = self.sessions.get(session_id)
        if record is None:
            return None
        if now - record.created_at > timedelta(seconds=lifetime_sec):
            del self.sessions[session_id]
            return None
        if now - record.last_seen > timedelta(seconds=idle_timeout_sec):
            del self.sessions[session_id]
            return None
        record.last_seen = now
        return record

    def destroy(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)

    def destroy_user(self, user_id: int) -> int:
        """Invalidate all sessions of a user (ANF-124). Returns count removed."""
        doomed = [sid for sid, rec in self.sessions.items() if rec.user_id == user_id]
        for sid in doomed:
            del self.sessions[sid]
        return len(doomed)

    def purge_expired(self, now: datetime, idle_timeout_sec: int, lifetime_sec: int = 12 * 3600) -> int:
        doomed = [
            sid for sid, rec in self.sessions.items()
            if now - rec.created_at > timedelta(seconds=lifetime_sec)
            or now - rec.last_seen > timedelta(seconds=idle_timeout_sec)
        ]
        for sid in doomed:
            del self.sessions[sid]
        return len(doomed)


session_store = SessionStore()
