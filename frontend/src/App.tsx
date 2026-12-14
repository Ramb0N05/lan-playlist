// App shell: public home, login dialog (Enter submits), role-based views (ANF-052).
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api/client";
import type { Me } from "./api/types";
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
import { Button, Card, Input } from "./components/ui";
import { APP_VERSION } from "./version";

type View = "public" | "user" | "admin";

const ADMIN_TAB_KEY = "lan-playlist-admin-tab";
const VIEW_KEY = "lan-playlist-view";

export default function App() {
  const queryClient = useQueryClient();
  const me = useQuery<Me>({ queryKey: ["me"], queryFn: () => api.get("/api/auth/me"), retry: false });
  const status = useQuery<{ server_version?: string }>({ queryKey: ["public-status-nav"], queryFn: () => api.get("/api/public/status"), retry: false });
  // persist the current page across reloads (all views, not only the admin tab)
  const [view, setView] = useState<View>(() => (localStorage.getItem(VIEW_KEY) as View) || "public");
  const [showLogin, setShowLogin] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [adminTab, setAdminTab] = useState<string>(() => localStorage.getItem(ADMIN_TAB_KEY) || "events");
  const [loginError, setLoginError] = useState<string | null>(null);

  useEffect(() => {
    localStorage.setItem(ADMIN_TAB_KEY, adminTab);
  }, [adminTab]);

  useEffect(() => {
    localStorage.setItem(VIEW_KEY, view);
  }, [view]);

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

  const allTabs: [string, string, string][] = [
    // E5: tab order - Audit-Log, Backend-Log, Daemon-Log first (aendert D-428/D-430)
    ["audit", "Audit-Log", "logs.audit.view"],
    ["logs-backend", "Backend-Log", "logs.backend.view"],  // D-106
    ["logs-daemon", "Daemon-Log", "logs.daemon.view"],  // D-106
    ["events", "Veranstaltung", "events.view"],
    ["users", "Nutzer", "users.view"],
    ["roles", "Rollen", "roles.manage"],
    ["playlist", "Playlist", "playlist.view"],
    ["monitoring", "Monitoring", "monitoring.view"],
    ["stats", "Statistik", "stats.view"],
  ];
  const tabs = allTabs.filter(([, , perm]) => hasPerm(perm));
  // fall back to the first permitted tab when the stored tab is not permitted
  const activeTab = tabs.some(([key]) => key === adminTab) ? adminTab : tabs[0]?.[0] ?? "";

  return (
    <div className="min-h-screen">
      {/* C9: below md the title/version block is the first row and all nav buttons
          share a new row underneath; from md on everything stays in one line */}
      <nav className="flex flex-col gap-2 border-b border-neutral-800 px-4 py-2 md:flex-row md:flex-wrap md:items-center">
        {/* B7: below md the first row is the title/version block plus logout/login right
            (ml-auto), vertically centered between the two text lines; from md on the
            whole nav stays one line (logout/login still pinned right via ml-auto) */}
        <div className="flex items-center">
          {/* block 1: title and version stacked in two lines */}
          <div className="flex flex-col">
            {/* B10: title at ~1.1rem */}
            <span className="text-[1.1rem] font-bold">LAN-Playlist</span>
            {/* B10: version line at ~0.7rem, "Backend" renamed to "API" (same content) */}
            <span className="text-[0.7rem] text-neutral-400" data-testid="nav-version">
              v{APP_VERSION} · API v{status.data?.server_version ?? "?"}
            </span>
          </div>
          {role ? (
            // T9: logout pinned to the far right with the soft danger look
            <Button variant="dangerSoft" onClick={() => logout.mutate()} testId="logout-button" className="ml-auto">Abmelden</Button>
          ) : (
            <Button onClick={() => setShowLogin(true)} testId="nav-login" className="ml-auto">Anmelden</Button>
          )}
        </div>
        {/* C9: md:contents dissolves this wrapper into the nav row from md on;
            below md the page buttons share their own row under the title block.
            E5: no page buttons at all without a login; the button row is centered */}
        {role && (
          <div className="flex flex-wrap items-center justify-center gap-2 md:contents">
            {/* T9: the active page's nav button is emerald (primary), inactive ones stay ghost - same pattern as the admin tabs */}
            <Button variant={effectiveView === "public" ? "primary" : "ghost"} onClick={() => setView("public")} testId="nav-public">Startseite</Button>
            <Button variant={effectiveView === "user" ? "primary" : "ghost"} onClick={() => setView("user")} testId="nav-user">Meine Übersicht</Button>
            {canAdmin && <Button variant={effectiveView === "admin" ? "primary" : "ghost"} onClick={() => setView("admin")} testId="nav-admin">Admin</Button>}
          </div>
        )}
      </nav>

      {showLogin && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60" data-testid="login-dialog">
          <Card className="w-80 space-y-2">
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
          </Card>
        </div>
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
        </div>
      )}
    </div>
  );
}
