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
  const isStaff = role === "admin" || role === "playlist_manager";
  // "Startseite" always shows the general public overview, independent of login
  const effectiveView: View = view === "public" ? "public" : view === "admin" && isStaff ? "admin" : view === "user" && role ? "user" : "public";

  const tabs: [string, string][] =
    role === "playlist_manager"
      ? [
          ["playlist", "Playlist"],
          ["users", "Nutzer"],
        ]
      : [
          ["events", "Veranstaltung"],
          ["users", "Nutzer"],
          ["roles", "Rollen"],
          ["playlist", "Playlist"],
          ["monitoring", "Monitoring"],
          ["audit", "Audit-Log"],
          ["logs-backend", "Backend-Log"],
          ["logs-daemon", "Daemon-Log"],
          ["stats", "Statistik"],
        ];

  return (
    <div className="min-h-screen">
      <nav className="flex flex-wrap items-center gap-2 border-b border-neutral-800 px-4 py-2">
        <span className="font-bold">LAN-Playlist</span>
        <span className="text-xs text-neutral-400" data-testid="nav-version">
          v{APP_VERSION} · Backend v{status.data?.server_version ?? "?"}
        </span>
        <Button variant="ghost" onClick={() => setView("public")} testId="nav-public">Startseite</Button>
        {role && <Button variant="ghost" onClick={() => setView("user")} testId="nav-user">Meine Übersicht</Button>}
        {isStaff && <Button variant="ghost" onClick={() => setView("admin")} testId="nav-admin">Admin</Button>}
        {role ? (
          <Button variant="ghost" onClick={() => logout.mutate()} testId="logout-button">Abmelden</Button>
        ) : (
          <Button onClick={() => setShowLogin(true)} testId="nav-login">Anmelden</Button>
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
      {effectiveView === "admin" && isStaff && (
        <div className="mx-auto max-w-5xl space-y-4 p-4" data-testid="admin-ui">
          <div className="flex flex-wrap gap-2" data-testid="admin-tabs">
            {tabs.map(([key, label]) => (
              <Button key={key} variant={adminTab === key ? "primary" : "ghost"} onClick={() => setAdminTab(key)} testId={`tab-${key}`}>
                {label}
              </Button>
            ))}
          </div>
          {adminTab === "events" && role === "admin" && <EventAdmin />}
          {adminTab === "users" && <UsersAdmin staffOnly={role === "playlist_manager"} />}
          {adminTab === "roles" && role === "admin" && <RolesAdmin />}
          {adminTab === "playlist" && <PlaylistAdmin />}
          {adminTab === "monitoring" && role === "admin" && <MonitoringAdmin />}
          {adminTab === "audit" && role === "admin" && <AuditAdmin />}
          {adminTab === "logs-backend" && role === "admin" && <LogsAdmin source="backend" />}
          {adminTab === "logs-daemon" && role === "admin" && <LogsAdmin source="daemon" />}
          {adminTab === "stats" && role === "admin" && <StatsAdmin />}
        </div>
      )}
    </div>
  );
}
