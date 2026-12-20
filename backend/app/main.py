"""FastAPI application factory and entrypoint.

Registers all routes, boots the SQLite schema, seeds the first admin from
ADMIN_USERNAME/ADMIN_PASSWORD (ANF-130) and starts the APScheduler jobs
(sunrise, watchdog, event window, session cleanup).
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from .auth.passwords import hash_password
from .config import get_settings
from .db import get_db, get_session_factory, init_db
from .models import Event, User
from .routes import (
    admin_audit,
    admin_event,
    admin_logs,
    admin_playback,
    admin_playlist,
    admin_roles,
    admin_stats,
    admin_users,
    auth,
    device,
    public,
    search,
    user,
)
from .plugins import admin_routes as admin_plugins
from .plugins import public_routes as plugins_public
from .scheduler import jobs
from .services import reset_time  # noqa: F401  (reset-time modes, used by the scheduler)
from .timeutil import utcnow_iso

logger = logging.getLogger("lan-playlist")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# MOD-130: ring buffer on the root logger for the Backend-Log admin view
# (container STDOUT logging stays unchanged)
from .services import logstore as _logstore  # noqa: E402

_logstore.attach_backend_handler()

scheduler = AsyncIOScheduler()


async def _run_watchdog() -> None:
    from .spotify.client import SpotifyClient

    factory = get_session_factory()
    db = factory()
    try:
        # D-567: watchdog_tick offloads its synchronous DB sections via
        # run_in_threadpool internally, so the event loop is never blocked by them
        await jobs.watchdog_tick(db, SpotifyClient())
    except Exception:
        logger.exception("watchdog tick failed")
    finally:
        db.close()


async def _run_resets() -> None:
    from fastapi.concurrency import run_in_threadpool

    from .spotify.client import SpotifyClient

    factory = get_session_factory()
    db = factory()
    try:
        await jobs.apply_due_resets(db, SpotifyClient())
        # D-567: the sync DB read + commit run in the threadpool, not on the event loop
        event = await run_in_threadpool(
            lambda: db.execute(select(Event).where(Event.status == "active")).scalars().first()
        )
        if event is not None:
            await jobs.ensure_sunrise_times(db, event)
            await run_in_threadpool(db.commit)
    except Exception:
        logger.exception("sunrise job failed")
    finally:
        db.close()


async def _run_volume_schedule() -> None:
    from .spotify.client import SpotifyClient

    factory = get_session_factory()
    db = factory()
    try:
        await jobs.apply_scheduled_volume(db, SpotifyClient())
    except Exception:
        logger.exception("volume schedule job failed")
    finally:
        db.close()


def _run_event_window() -> None:
    # D-567: this job is a plain sync function - the AsyncIOScheduler runs it in its
    # threadpool executor, so its DB work never blocks the event loop
    factory = get_session_factory()
    db = factory()
    try:
        jobs.finish_elapsed_events(db)
    except Exception:
        logger.exception("event window job failed")
    finally:
        db.close()


def seed_first_admin() -> None:
    """ANF-130: on first start create the admin from env vars."""
    settings = get_settings()
    factory = get_session_factory()
    db = factory()
    try:
        existing = db.execute(select(User)).first()
        if existing:
            return
        if not settings.admin_username or not settings.admin_password:
            raise RuntimeError(
                "No users exist and ADMIN_USERNAME/ADMIN_PASSWORD are not set - cannot start (ANF-130)"
            )
        admin = User(
            username=settings.admin_username,
            role="admin",
            password_hash=hash_password(settings.admin_password),
            login_disabled=0,
            created_at=utcnow_iso(),
        )
        db.add(admin)
        db.commit()
        logger.info("First admin account created from ADMIN_USERNAME (ANF-130)")
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # D-457: backfill the persistent play counters from existing play_history rows
    # (idempotent via the persisted rating state on each row)
    from .services.play_counters import backfill_play_counters

    _db = get_session_factory()()
    try:
        backfill_play_counters(_db)
        # D-519: bpm/key of recordings are daemon-reported now - no backend-side
        # estimation backfill at start (D-505 backfill_bpm removed)
        _db.commit()
    finally:
        _db.close()
    seed_first_admin()
    # D-450: restore persisted QUOTA_EXCEEDED cooldowns so they survive a container
    # restart and keep short-circuiting without a network call
    from .spotify.quota import load_persisted

    loaded = load_persisted()
    if loaded:
        logger.info("Restored %d persisted quota cooldown(s)", loaded)
    settings = get_settings()
    # PLG-ANF-005: scan the plugins volume at startup and mount plugin routers
    # contributed via the `router` hook (MOD-B5); a missing plugins_dir is a no-op
    try:
        from .plugins.admin_routes import get_loader, get_storage
        from .plugins.registry import get_registry

        storage = get_storage()
        loader = get_loader()
        loaded = loader.scan()
        if loaded:
            logger.info("Plugin scan: %d plugin(s) loaded from %s", len(loaded), settings.plugins_dir)
        for plugin_router in get_registry().routers():
            app.include_router(plugin_router)
    except Exception:
        logger.exception("plugin startup scan failed")
    # D-517: capture the main event loop - heartbeat-triggered background jobs
    # (watchdog tick, shuffle auto-disable, waveform_record push) are scheduled on it
    # via run_coroutine_threadsafe, so shared async clients are never used cross-loop
    jobs.set_main_loop(asyncio.get_running_loop())
    # watchdog interval is configurable via WATCHDOG_INTERVAL_SEC, minimum 1s (NFR-005);
    # coalesce + max_instances keep ticks from piling up when one run is slow (e.g. 429)
    watchdog_sec = max(1, settings.watchdog_interval_sec)
    scheduler.add_job(_run_event_window, "interval", minutes=1, id="event_window", replace_existing=True, coalesce=True, max_instances=2, misfire_grace_time=30)
    scheduler.add_job(_run_resets, "interval", minutes=1, id="sunrise_reset", replace_existing=True, coalesce=True, max_instances=2, misfire_grace_time=30)
    scheduler.add_job(_run_watchdog, "interval", seconds=watchdog_sec, id="watchdog", replace_existing=True, coalesce=True, max_instances=3, misfire_grace_time=watchdog_sec)
    # volume_schedule runs every second: minute-resolution schedule points are resolved
    # in the second grid, changes take effect at most 1 s after the curve time
    scheduler.add_job(_run_volume_schedule, "interval", seconds=1, id="volume_schedule", replace_existing=True, coalesce=True, max_instances=3, misfire_grace_time=1)
    scheduler.start()
    logger.info("Scheduler started (sunrise, watchdog, event window, volume_schedule)")
    yield
    scheduler.shutdown(wait=False)


def create_app() -> FastAPI:
    from .version import get_version

    app = FastAPI(title="lan-playlist", version=get_version(), lifespan=lifespan)

    @app.middleware("http")
    async def add_version_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-App-Version"] = get_version()
        return response

    for module in (public, auth, user, search, admin_event, admin_users, admin_playlist, admin_playback, admin_audit, admin_roles, admin_stats, admin_logs, admin_plugins, plugins_public, device):
        app.include_router(module.router)

    from .spotify.auth import auth_states

    @app.get("/callback", include_in_schema=False)
    async def spotify_callback(code: str | None = None, state: str | None = None, error: str | None = None):
        """App-level Spotify redirect target (ANF-152): exchanges the code directly
        when the redirect URI points at this server (e.g. LAN IP); the manual
        copy-back in the AdminUI remains as fallback."""
        from datetime import datetime, timedelta, timezone

        from fastapi.responses import HTMLResponse

        from .models import SpotifyAccount
        from .spotify.auth import SCOPES
        from .spotify.client import SpotifyClient
        from .timeutil import utcnow_iso
        from sqlalchemy import select

        if error:
            return HTMLResponse(f"<h1>Autorisierung fehlgeschlagen</h1><p>{error}</p>", status_code=400)
        if not code or not state:
            return HTMLResponse("<h1>Ungültiger Callback</h1>", status_code=400)
        entry = auth_states.pop(state)
        if entry is None:
            return HTMLResponse("<h1>Ungültiger state</h1>", status_code=400)
        account, redirect_uri = entry
        settings = get_settings()
        client = SpotifyClient()
        try:
            tokens = await client.exchange_code(code, redirect_uri or settings.spotify_redirect_uri, settings.spotify_client_id, settings.spotify_client_secret)
        except Exception as exc:
            return HTMLResponse(f"<h1>Token-Austausch fehlgeschlagen</h1><p>{exc}</p>", status_code=502)
        factory = get_session_factory()
        db = factory()
        try:
            acc = db.execute(select(SpotifyAccount).where(SpotifyAccount.account == account)).scalar_one_or_none()
            if acc is None:
                acc = SpotifyAccount(account=account, authorized_at=utcnow_iso(), scopes=SCOPES[account])
                db.add(acc)
            acc.access_token = tokens["access_token"]
            acc.refresh_token = tokens.get("refresh_token", acc.refresh_token)
            acc.expires_at = (datetime.now(timezone.utc) + timedelta(seconds=tokens.get("expires_in", 3600))).isoformat()
            acc.authorized_at = utcnow_iso()
            try:
                profile = await client.get_current_user_profile(acc.access_token)
                acc.spotify_user_id = profile.get("id")
                acc.spotify_display_name = profile.get("display_name")
                acc.spotify_email = profile.get("email")
            except Exception:
                pass
            db.commit()
        finally:
            db.close()
        return HTMLResponse("<h1>Autorisierung erfolgreich</h1><p>Dieses Fenster kann geschlossen werden. Zurück zur AdminUI.</p>")

    from fastapi.exceptions import RequestValidationError

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # friendly, specific validation messages in the unified error schema
        messages = []
        for err in exc.errors():
            msg = err.get("msg", "")
            if msg.startswith("Value error, "):
                msg = msg[len("Value error, ") :]
            messages.append(msg or "Ungültige Eingabe")
        safe_errors = [
            {"loc": [str(x) for x in e.get("loc", [])], "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "validation", "message": "; ".join(messages), "details": {"errors": safe_errors}}},
        )

    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        # unified error schema: {"error": {"code": ..., "message": ...}} (section 19)
        detail = exc.detail
        if isinstance(detail, dict) and "error" in detail:
            return JSONResponse(status_code=exc.status_code, content=detail)
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": "http_error", "message": str(detail)}})

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal", "message": "Interner Fehler"}},
        )

    # Frontend dist: explicit env (set in the Docker image) with repo-layout fallback
    candidates = [
        Path(os.environ["FRONTEND_DIST"]) if os.environ.get("FRONTEND_DIST") else None,
        Path(__file__).resolve().parent.parent.parent / "frontend" / "dist",  # repo layout
        Path(__file__).resolve().parent.parent / "frontend" / "dist",  # container layout (/app)
    ]
    static_dir = next((c for c in candidates if c and c.is_dir()), None)
    if static_dir is not None:
        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str):
            if full_path.startswith("api/"):
                return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": "Not Found"}})
            candidate = static_dir / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(static_dir / "index.html")

    return app


app = create_app()
