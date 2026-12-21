// App shell: public home, login dialog (Enter submits), role-based views (ANF-052).
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api/client";
import type { Me, PublicStatus } from "./api/types";
import { PublicHome } from "./pages/PublicHome";
import { UserView } from "./pages/UserView";
import { EventAdmin } from "./pages/admin/EventAdmin";
import { UsersAdmin } from "./pages/admin/UsersAdmin";
import { PlaylistAdmin } from "./pages/admin/PlaylistAdmin";
import { MonitoringAdmin } from "./pages/admin/MonitoringAdmin";
import { AuditAdmin } from "./pages/admin/AuditAdmin";
import { LogsAdmin } from "./pages/admin/LogsAdmin";
import { StatsAdmin } from "./pages/admin/StatsAdmin";
import { RolesAdmin } from "./pages/admin/RolesAdmin";
import { PluginsAdmin } from "./pages/admin/PluginsAdmin"; // PLG-ANF-009
import { Button, Input } from "./components/ui";
import { Dialog } from "./components/Dialog";
import { applyTheme, DEFAULT_THEME } from "./lib/theme";
import { applyFaviconSet, logoUrl, motifForDayIndex } from "./lib/logos";
import { NAV_STATUS_POLL_MS } from "./hooks/polling";
import { useFeatureCatalog } from "./hooks/featureCatalog"; // PLG-ANF-011
import { useAdminTabs } from "./hooks/adminTabs"; // PLG-ANF-011 (MOD-F1)
import { APP_VERSION } from "./version";

type View = "public" | "user" | "admin";

const ADMIN_TAB_KEY = "lan-playlist-admin-tab";
const VIEW_KEY = "lan-playlist-view";

export default function App() {
  const queryClient = useQueryClient();
  const me = useQuery<Me>({ queryKey: ["me"], queryFn: () => api.get("/api/auth/me"), retry: false });
  // D-462: the nav status poll runs with the same interval as the public page so the
  // day-rotated logo motif (day_index % 3) switches live
  const status = useQuery<PublicStatus>({ queryKey: ["public-status-nav"], queryFn: () => api.get("/api/public/status"), retry: false, refetchInterval: NAV_STATUS_POLL_MS }); // D-492: nav poll stays fixed at 5 s
  // D-462: active logo motif from the event day index (0 without an active event)
  const motif = motifForDayIndex(status.data?.day_index ?? 0);
  useEffect(() => {
    applyFaviconSet(motif);
  }, [motif]);
  // persist the current page across reloads (all views, not only the admin tab)
  const [view, setView] = useState<View>(() => (localStorage.getItem(VIEW_KEY) as View) || "public");
  const [showLogin, setShowLogin] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [adminTab, setAdminTab] = useState<string>(() => localStorage.getItem(ADMIN_TAB_KEY) || "events");
  // PLG-ANF-011 (MOD-F2/F4): merged feature catalog + theme plugins from the backend
  const featureCatalog = useFeatureCatalog();
  // PLG-ANF-011 (MOD-F1): plugin admin tabs whose JS bundle loads as a static asset
  const [pluginComponents, setPluginComponents] = useState<Record<string, any>>({});
  const [loginError, setLoginError] = useState<string | null>(null);

  useEffect(() => {
    localStorage.setItem(ADMIN_TAB_KEY, adminTab);
  }, [adminTab]);

  useEffect(() => {
    localStorage.setItem(VIEW_KEY, view);
  }, [view]);

  // D-452 + D-622: apply the per-user theme plugin (tokens on :root, data-theme on
  // <html>, optional overrides.css); without login the :root fallback (dark) applies
  useEffect(() => {
    applyTheme(me.data?.theme ?? DEFAULT_THEME, featureCatalog.data?.themes ?? []);
  }, [me.data?.theme, featureCatalog.data?.themes]);

  const login = useMutation({
    mutationFn: (body: { username: string; password: string }) => api.post<Me>("/api/auth/login", body),
    onSuccess: (data) => {
      setShowLogin(false);
      setLoginError(null);
      setUsername("");  // clear the login dialog after successful login
      setPassword("");
      queryClient.setQueryData(["me"], data);
      // admin and playlist_manager land in the staff area, plain users in their overview
      setView(data.role === "user" ? "user" : "admin");
    },
    onError: (e: any) => setLoginError(e.message),
  });

  const logout = useMutation({
    mutationFn: () => api.post("/api/auth/logout"),
    onSuccess: () => {
      // immediate logout without reload: drop cached session state at once
      queryClient.setQueryData(["me"], null);
      queryClient.removeQueries({ queryKey: ["me"] });
      setView("public");
    },
  });

  const role = me.data?.role ?? null;
  // T2: admin tabs derive from the effective permissions of /api/auth/me, not from role names
  const perms = me.data?.permissions ?? {};
  const hasPerm = (p: string) => !!perms[p];
  const canAdmin = Object.values(perms).some(Boolean);
  // "Startseite" always shows the general public overview, independent of login
  const effectiveView: View = view === "public" ? "public" : view === "admin" && canAdmin ? "admin" : view === "user" && role ? "user" : "public";

  const coreTabs: [string, string, string][] = [
    // D-441 (aendert D-428/D-435): Veranstaltung first, the three log tabs sit
    // between Monitoring and Statistik (internal order Audit-Log, Backend-Log, Daemon-Log)
    ["events", "Veranstaltung", "events.view"],
    ["users", "Nutzer", "users.view"],
    ["roles", "Rollen", "roles.manage"],
    ["playlist", "Playlist", "playlist.view"],
    ["monitoring", "Monitoring", "monitoring.view"],
    ["audit", "Audit-Log", "logs.audit.view"],
    ["logs-backend", "Backend-Log", "logs.backend.view"],  // D-106
    ["logs-daemon", "Daemon-Log", "logs.daemon.view"],  // D-106
    ["stats", "Statistik", "stats.view"],
    ["plugins", "Plugins", "plugins.manage"],  // PLG-ANF-009
  ];
  // PLG-ANF-011 (MOD-F1): core tabs plus plugin tabs from GET /api/admin/plugins/ui
  const { tabs: allTabs, pluginTabs } = useAdminTabs(coreTabs, hasPerm, canAdmin);
  const tabs = allTabs.filter(([, , perm]) => !perm || hasPerm(perm));
  // fall back to the first permitted tab when the stored tab is not permitted
  const activeTab = tabs.some(([key]) => key === adminTab) ? adminTab : tabs[0]?.[0] ?? "";
  // load the JS bundle of the active plugin tab as a static asset (dynamic import, no eval)
  useEffect(() => {
    const descriptor = pluginTabs[activeTab];
    if (!descriptor?.url || pluginComponents[activeTab]) return;
    let cancelled = false;
    import(/* @vite-ignore */ descriptor.url)
      .then((mod) => {
        if (!cancelled) setPluginComponents((prev) => ({ ...prev, [activeTab]: mod.default ?? mod }));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [activeTab, pluginTabs, pluginComponents]);

  return (
    <div className="min-h-screen">
      {/* D-440: nav as a 3-column grid - title/version left, page buttons in the exact
          display center (middle column from md, own centered row below md), login/logout
          right-aligned in every view (column 2 below md, column 3 from md) */}
      <nav className="grid grid-cols-[1fr_auto] items-center gap-2 border-b border-neutral-800 px-4 py-2 md:grid-cols-[1fr_auto_1fr]">
        {/* block 1: title and version stacked in two lines (left grid column, first row);
            D-462: the nav logo (48x48, active motif) sits in the same grid cell, left of
            the text block, vertically centered; -my-2 compensates the nav's py-2 so the
            logo never grows the nav height */}
        <div className="col-start-1 row-start-1 flex items-center gap-2">
          <img
            src={logoUrl(motif)}
            alt="LAN-Playlist Logo"
            className="-my-2 h-12 w-12 shrink-0"
            data-testid="nav-logo"
          />
          <div className="flex flex-col">
            {/* B10: title at ~1.1rem */}
            <span className="text-[1.1rem] font-bold">LAN-Playlist</span>
            {/* B10: version line at ~0.7rem, "Backend" renamed to "API" (same content) */}
            <span className="text-[0.7rem] text-neutral-400" data-testid="nav-version">
              v{APP_VERSION} · API v{status.data?.server_version ?? "?"}
            </span>
          </div>
        </div>
        {/* E5: no page buttons at all without a login; below md they share their own
            centered row under the title (col-span-2), from md they occupy the middle
            grid column so they sit exactly at the display center */}
        {role && (
          <div className="col-span-2 row-start-2 flex flex-wrap items-center justify-center gap-2 md:col-span-1 md:col-start-2 md:row-start-1">
            {/* T9: the active page's nav button is emerald (primary), inactive ones stay ghost - same pattern as the admin tabs */}
            <Button variant={effectiveView === "public" ? "primary" : "ghost"} onClick={() => setView("public")} testId="nav-public">Startseite</Button>
            <Button variant={effectiveView === "user" ? "primary" : "ghost"} onClick={() => setView("user")} testId="nav-user">Meine Übersicht</Button>
            {canAdmin && <Button variant={effectiveView === "admin" ? "primary" : "ghost"} onClick={() => setView("admin")} testId="nav-admin">Admin</Button>}
          </div>
        )}
        {/* D-440: login/logout always right-aligned - second column below md, third
            column from md (T9: soft danger look for logout) */}
        <div className="col-start-2 row-start-1 justify-self-end md:col-start-3">
          {role ? (
            <Button variant="dangerSoft" onClick={() => logout.mutate()} testId="logout-button" className="ml-auto">Abmelden</Button>
          ) : (
            <Button onClick={() => setShowLogin(true)} testId="nav-login" className="ml-auto">Anmelden</Button>
          )}
        </div>
      </nav>

      {showLogin && (
        // D-602: shared dialog helper (backdrop click closes)
        <Dialog testId="login-dialog" onClose={() => setShowLogin(false)} className="w-80 space-y-2">
          <h2 className="text-lg font-semibold">Anmelden</h2>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                login.mutate({ username, password });
              }}
            >
              <div className="space-y-2">
                <Input
                  placeholder="Benutzername"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  data-testid="login-username"
                  autoFocus
                />
                <Input
                  type="password"
                  placeholder="Passwort"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  data-testid="login-password"
                />
                {loginError && <div className="text-sm text-red-400" data-testid="login-error">{loginError}</div>}
                <div className="flex gap-2">
                  <Button type="submit" testId="login-submit">Anmelden</Button>
                  <Button variant="ghost" onClick={() => setShowLogin(false)}>Abbrechen</Button>
                </div>
              </div>
            </form>
        </Dialog>
      )}

      {effectiveView === "public" && <PublicHome onLogin={() => setShowLogin(true)} isLoggedIn={!!role} />}
      {effectiveView === "user" && <UserView />}
      {effectiveView === "admin" && canAdmin && (
        <div className="mx-auto max-w-5xl space-y-4 p-4" data-testid="admin-ui">
          <div className="flex flex-wrap justify-center gap-2" data-testid="admin-tabs">
            {tabs.map(([key, label]) => (
              <Button key={key} variant={activeTab === key ? "primary" : "ghost"} onClick={() => setAdminTab(key)} testId={`tab-${key}`}>
                {label}
              </Button>
            ))}
          </div>
          {activeTab === "events" && <EventAdmin />}
          {activeTab === "users" && <UsersAdmin staffOnly={!hasPerm("users.manage")} />}
          {activeTab === "roles" && <RolesAdmin />}
          {activeTab === "playlist" && <PlaylistAdmin />}
          {activeTab === "monitoring" && <MonitoringAdmin />}
          {activeTab === "audit" && <AuditAdmin />}
          {activeTab === "logs-backend" && <LogsAdmin source="backend" />}
          {activeTab === "logs-daemon" && <LogsAdmin source="daemon" />}
          {activeTab === "stats" && <StatsAdmin />}
          {activeTab === "plugins" && <PluginsAdmin />}
          {/* PLG-ANF-011 (MOD-F1): plugin tab content - the bundle's default export when
              loaded, otherwise a placeholder panel with the tab label */}
          {activeTab !== "plugins" && pluginTabs[activeTab] &&
            (pluginComponents[activeTab] ? (
              (() => {
                const C = pluginComponents[activeTab];
                return <C />;
              })()
            ) : (
              <div className="rounded border border-neutral-800 p-4 text-sm text-neutral-400" data-testid={`tab-content-${activeTab}`}>
                {pluginTabs[activeTab].label}
              </div>
            ))}
        </div>
      )}
    </div>
  );
}
