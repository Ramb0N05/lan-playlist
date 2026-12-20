"""Route registry (MOD-B5): CORE_ROUTERS is the ordered list of all core routers;
app.main mounts them via the registry, app.plugins.registry contributes plugin routers."""

from . import (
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

CORE_ROUTERS = [
    public.router,
    auth.router,
    user.router,
    search.router,
    admin_event.router,
    admin_users.router,
    admin_playlist.router,
    admin_playback.router,
    admin_audit.router,
    admin_roles.router,
    admin_stats.router,
    admin_logs.router,
    device.router,
]
