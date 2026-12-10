// App shell: public home, login dialog, role-based views (ANF-052).
import { useState } from "react";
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
import { StatsAdmin } from "./pages/admin/StatsAdmin";
import { Button, Card, Input } from "./components/ui";

type View = "public" | "user" | "admin";

export default function App() {
  const queryClient = useQueryClient();
  const me = useQuery<Me>({ queryKey: ["me"], queryFn: () => api.get("/api/auth/me"), retry: false });
  const [view, setView] = useState<View>("public");
  const [showLogin, setShowLogin] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [adminTab, setAdminTab] = useState("events");
  const [loginError, setLoginError] = useState<string | null>(null);

  const login = useMutation({
    mutationFn: (body: { username: string; password: string }) => api.post<Me>("/api/auth/login", body),
    onSuccess: (data) => {
      setShowLogin(false);
      setLoginError(null);
      queryClient.invalidateQueries({ queryKey: ["me"] });
      setView(data.role === "admin" ? "admin" : "user");
    },
    onError: (e: any) => setLoginError(e.message),
  });

  const logout = useMutation({
    mutationFn: () => api.post("/api/auth/logout"),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["me"] });
      setView("public");
    },
  });

  const role = me.data?.role;
  const effectiveView: View = role ? (role === "admin" ? (view === "public" ? "admin" : view) : "user") : "public";

  return (
    <div className="min-h-screen">
      <nav className="flex flex-wrap items-center gap-2 border-b border-neutral-800 px-4 py-2">
        <span className="font-bold">LAN-Playlist</span>
        {role && (
          <>
            <Button variant="ghost" onClick={() => setView("public")} testId="nav-public">Startseite</Button>
            <Button variant="ghost" onClick={() => setView("user")} testId="nav-user">Meine Übersicht</Button>
            {role === "admin" && (
              <>
                <Button variant="ghost" onClick={() => setView("admin")} testId="nav-admin">Admin</Button>
              </>
            )}
            <Button variant="ghost" onClick={() => logout.mutate()} testId="logout-button">Abmelden</Button>
          </>
        )}
        {!role && (
          <Button onClick={() => setShowLogin(true)} testId="nav-login">Anmelden</Button>
        )}
      </nav>

      {showLogin && (
        <div className="fixed inset-0 flex items-center justify-center bg-black/60" data-testid="login-dialog">
          <Card className="w-80 space-y-2">
            <h2 className="text-lg font-semibold">Anmelden</h2>
            <Input placeholder="Benutzername" value={username} onChange={(e) => setUsername(e.target.value)} data-testid="login-username" />
            <Input type="password" placeholder="Passwort" value={password} onChange={(e) => setPassword(e.target.value)} data-testid="login-password" />
            {loginError && <div className="text-sm text-red-400" data-testid="login-error">{loginError}</div>}
            <div className="flex gap-2">
              <Button onClick={() => login.mutate({ username, password })} testId="login-submit">Anmelden</Button>
              <Button variant="ghost" onClick={() => setShowLogin(false)}>Abbrechen</Button>
            </div>
          </Card>
        </div>
      )}

      {effectiveView === "public" && <PublicHome onLogin={() => setShowLogin(true)} />}
      {effectiveView === "user" && <UserView />}
      {effectiveView === "admin" && role === "admin" && (
        <div className="mx-auto max-w-5xl space-y-4 p-4" data-testid="admin-ui">
          <div className="flex flex-wrap gap-2" data-testid="admin-tabs">
            {[
              ["events", "Veranstaltung"],
              ["users", "Nutzer"],
              ["playlist", "Playlist"],
              ["monitoring", "Monitoring"],
              ["audit", "Audit-Log"],
              ["stats", "Statistik"],
            ].map(([key, label]) => (
              <Button key={key} variant={adminTab === key ? "primary" : "ghost"} onClick={() => setAdminTab(key)} testId={`tab-${key}`}>
                {label}
              </Button>
            ))}
          </div>
          {adminTab === "events" && <EventAdmin />}
          {adminTab === "users" && <UsersAdmin />}
          {adminTab === "playlist" && <PlaylistAdmin />}
          {adminTab === "monitoring" && <MonitoringAdmin />}
          {adminTab === "audit" && <AuditAdmin />}
          {adminTab === "stats" && <StatsAdmin />}
        </div>
      )}
    </div>
  );
}
