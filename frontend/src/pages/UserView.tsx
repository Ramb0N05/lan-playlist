// ANF-060..062: user view - budget, reset time, own songs, search/link submit, password change.
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { usePollingQuery } from "../hooks/polling";
import type { MeOverview, SearchResult } from "../api/types";
import { SpotifyAttribution } from "../components/Attribution";
import { Button, Card, Input, formatDuration, formatSec } from "../components/ui";

export function UserView() {
  const queryClient = useQueryClient();
  const overview = usePollingQuery<MeOverview>(["me-overview"], "/api/me/overview");
  const [query, setQuery] = useState("");
  const [link, setLink] = useState("");
  const [searchOffset, setSearchOffset] = useState("0");
  const [oldPw, setOldPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [message, setMessage] = useState<string | null>(null);

  const search = usePollingQuery<SearchResult>(
    ["search", query, searchOffset],
    `/api/search?q=${encodeURIComponent(query)}&offset=${Number(searchOffset)}`,
    { enabled: query.length > 0, refetchInterval: false },
  );

  const submit = useMutation({
    mutationFn: (body: { spotify_track_id?: string; link?: string }) => api.post("/api/me/songs", body),
    onSuccess: () => {
      setMessage("Song hinzugefügt.");
      setLink("");
      queryClient.invalidateQueries({ queryKey: ["me-overview"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  const removeSong = useMutation({
    mutationFn: (id: number) => api.del(`/api/me/songs/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["me-overview"] }),
    onError: (e: any) => setMessage(e.message),
  });

  const changePw = useMutation({
    mutationFn: (body: { old_password: string; new_password: string }) => api.post("/api/auth/password", body),
    onSuccess: () => setMessage("Passwort geändert."),
    onError: (e: any) => setMessage(e.message),
  });

  const o = overview.data;
  return (
    <div className="mx-auto max-w-3xl space-y-4 p-4" data-testid="user-view">
      <h1 className="text-2xl font-bold">Meine Übersicht</h1>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Mein Budget</h2>
        <div className="space-y-1 text-sm" data-testid="budget-box">
          <div data-testid="budget-remaining">Restbudget heute: {o ? formatSec(o.budget_remaining_sec) : "–"}</div>
          <div data-testid="next-reset">
            Nächster Reset: {o?.next_reset_ts ? new Date(o.next_reset_ts).toLocaleString("de-DE") : "–"}
          </div>
          <div data-testid="gaming-status">
            Gaming-Session bestätigt: {o?.gaming_done ? "ja" : "nein"} · Bonus beansprucht: {o?.bonus_claimed ? "ja" : "nein"}
          </div>
        </div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Song einreichen</h2>
        <div className="space-y-2">
          <Input
            placeholder="Spotify-Suche…"
            value={query}
            data-testid="search-field"
            onChange={(e) => {
              setQuery(e.target.value);
              setSearchOffset("0");
            }}
          />
          {search.data?.items?.length ? (
            <ul className="space-y-1 text-sm" data-testid="search-results">
              {search.data.items.map((t) => (
                <li key={t.id} className="flex items-center justify-between gap-2">
                  <span>
                    {t.title} – {t.artist} ({formatDuration(t.duration_ms)})
                  </span>
                  <Button onClick={() => submit.mutate({ spotify_track_id: t.id })} testId={`add-${t.id}`}>
                    Hinzufügen
                  </Button>
                </li>
              ))}
              <li className="flex gap-2">
                <Button disabled={Number(searchOffset) === 0} onClick={() => setSearchOffset(String(Math.max(0, Number(searchOffset) - 10)))}>
                  Zurück
                </Button>
                <Button
                  disabled={Number(searchOffset) + 10 >= (search.data?.total ?? 0)}
                  onClick={() => setSearchOffset(String(Number(searchOffset) + 10))}
                  testId="search-next"
                >
                  Weiter
                </Button>
              </li>
            </ul>
          ) : null}
          <Input
            placeholder="Spotify-Track-Link (open.spotify.com/track/… oder spotify:track:…)"
            value={link}
            data-testid="link-field"
            onChange={(e) => setLink(e.target.value)}
          />
          <Button onClick={() => submit.mutate({ link })} disabled={!link} testId="link-submit">
            Link einreichen
          </Button>
          {message && <div className="text-sm text-amber-400" data-testid="user-message">{message}</div>}
        </div>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Meine Songs</h2>
        <ul className="space-y-1 text-sm" data-testid="my-songs">
          {o?.songs?.length ? (
            o.songs.map((s) => (
              <li key={s.id} className="flex items-center justify-between gap-2">
                <span>
                  {s.position + 1}. {s.title} – {s.artist} ({formatDuration(s.duration_ms)})
                </span>
                {s.removable && (
                  <Button variant="danger" onClick={() => removeSong.mutate(s.id)} testId={`remove-${s.id}`}>
                    Entfernen
                  </Button>
                )}
              </li>
            ))
          ) : (
            <li>Keine eigenen Songs.</li>
          )}
        </ul>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Passwort ändern</h2>
        <div className="space-y-2" data-testid="password-box">
          <Input type="password" placeholder="Altes Passwort" value={oldPw} onChange={(e) => setOldPw(e.target.value)} />
          <Input type="password" placeholder="Neues Passwort" value={newPw} onChange={(e) => setNewPw(e.target.value)} />
          <Button
            onClick={() => changePw.mutate({ old_password: oldPw, new_password: newPw })}
            disabled={!oldPw || !newPw}
            testId="password-change"
          >
            Passwort speichern
          </Button>
        </div>
      </Card>

      <footer>
        <SpotifyAttribution />
      </footer>
    </div>
  );
}
