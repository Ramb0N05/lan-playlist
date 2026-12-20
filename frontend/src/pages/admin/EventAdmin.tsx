// ANF-070, ANF-071: event form with concept prefill, config view, status changes, spotify auth.
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { useDebouncedValue } from "../../hooks/debounce";
import { usePollingQuery } from "../../hooks/polling";
import { formatDateTime } from "../../lib/datetime";
import { Button, Card, Input, Select, Toggle } from "../../components/ui";
import { ConfirmDialog } from "../../components/Dialog";
import { VolumeScheduleEditor } from "../../components/VolumeScheduleEditor";

interface EventItem {
  id: number;
  name: string;
  start_ts: string;
  end_ts: string;
  status: string;
  active_playlist_id: string;
  active_playlist_name: string | null;
  timezone: string;
  latest_add_time: string | null;
  location_lat: number;
  location_lng: number;
  config: {
    budget_day1_min: number;
    budget_following_days_min: number;
    max_song_min: number;
    bonus_min_min: number;
    bonus_max_min: number;
    bonus_per_day: number;
    add_after_sunrise: boolean;
    gaming_required: boolean;
    budget_reset_mode: string;
    sunrise_source: string;
    reset_fixed_time: string | null; // block 12
    add_mode?: string; // D-558: song-add position mode
    volume_mode?: string; // volume slider mode on the public page (everyone|admin|schedule)
  } | null;
}

// D-443: the reset-mode options come from the shared map (lib/resetModes.ts), so the
// dropdown and all reset-date displays always show identical label texts
import { RESET_MODE_OPTIONS } from "../../lib/resetModes";

// all IANA zones known to the browser (fallback: common list)
const TIMEZONES: string[] =
  typeof Intl !== "undefined" && "supportedValuesOf" in Intl
    ? (Intl as any).supportedValuesOf("timeZone")
    : ["Europe/Berlin", "Europe/Zurich", "Europe/Vienna", "UTC"];

// round to 4 decimal places (mathematical rounding)
const round4 = (v: string): string => {
  const n = Number(v);
  if (Number.isNaN(n)) return v;
  return String(Math.round(n * 10000) / 10000);
};

export function EventAdmin() {
  const queryClient = useQueryClient();
  const events = usePollingQuery<{ events: EventItem[]; ephemeris_available?: boolean }>(["admin-events"], "/api/admin/events");
  const activeEvent = events.data?.events?.find((e) => e.status === "active") ?? null;
  // block 12: the Mars option stays disabled while the JPL ephemeris is not available
  const ephemerisAvailable = events.data?.ephemeris_available ?? false;
  const spotifyStatus = usePollingQuery<any>(["spotify-status"], "/api/admin/spotify/status");
  const [form, setForm] = useState({
    name: "",
    start_ts: "",
    end_ts: "",
    latest_add_time: "",
    active_playlist_id: "",
    location_lat: "52.52",
    location_lng: "13.405",
    timezone: "Europe/Berlin",
    budget_day1_min: 10,
    budget_following_days_min: 5,
    max_song_min: 8,
    bonus_min_min: 2,
    bonus_max_min: 5,
    bonus_per_day: 1,
    add_after_sunrise: true,
    gaming_required: true,
    budget_reset_mode: "additive",
    sunrise_source: "sunrise", // block 12: default reset mode
    reset_fixed_time: "06:00",
    add_mode: "standard", // D-558: default song-add mode
    volume_mode: "admin", // default volume mode (admin)
  });
  const [message, setMessage] = useState<string | null>(null);
  // D-602: saving the ACTIVE event opens a forced confirm dialog (replaces window.confirm)
  const [confirmActiveSave, setConfirmActiveSave] = useState(false);

  // D-514: reset-term preview - the dropdown/time changes are debounced (~300 ms) and
  // the preview of the next reset for today's event day is loaded from the backend
  const debouncedSource = useDebouncedValue(form.sunrise_source, 300);
  const debouncedFixedTime = useDebouncedValue(form.reset_fixed_time, 300);
  const resetPreview = useQuery<{ ts: string | null; source: string; error: string | null }>({
    queryKey: ["reset-preview", activeEvent?.id, debouncedSource, debouncedFixedTime],
    queryFn: () =>
      api.get<{ ts: string | null; source: string; error: string | null }>(
        `/api/admin/events/${activeEvent?.id}/reset-preview?source=${encodeURIComponent(debouncedSource)}` +
          (debouncedFixedTime ? `&fixed_time=${encodeURIComponent(debouncedFixedTime)}` : ""),
      ),
    enabled: !!activeEvent,
    refetchOnWindowFocus: false,
  });

  // when an event is active, the form switches to edit mode and is prefilled with its values
  const [editMode, setEditMode] = useState(false);
  useEffect(() => {
    if (activeEvent && !editMode) {
      setEditMode(true);
      setForm((f) => ({
        ...f,
        name: activeEvent.name,
        start_ts: activeEvent.start_ts.slice(0, 16),
        end_ts: activeEvent.end_ts.slice(0, 16),
        latest_add_time: activeEvent.latest_add_time ? activeEvent.latest_add_time.slice(0, 16) : "",
        active_playlist_id: activeEvent.active_playlist_id,
        location_lat: String(activeEvent.location_lat),
        location_lng: String(activeEvent.location_lng),
        timezone: activeEvent.timezone,
        ...(activeEvent.config
          ? {
              budget_day1_min: activeEvent.config.budget_day1_min,
              budget_following_days_min: activeEvent.config.budget_following_days_min,
              max_song_min: activeEvent.config.max_song_min,
              bonus_min_min: activeEvent.config.bonus_min_min,
              bonus_max_min: activeEvent.config.bonus_max_min,
              bonus_per_day: activeEvent.config.bonus_per_day,
              add_after_sunrise: activeEvent.config.add_after_sunrise,
              gaming_required: activeEvent.config.gaming_required,
              budget_reset_mode: activeEvent.config.budget_reset_mode,
              sunrise_source: activeEvent.config.sunrise_source,
              reset_fixed_time: activeEvent.config.reset_fixed_time ?? "06:00",
              add_mode: activeEvent.config.add_mode ?? "standard",
              volume_mode: activeEvent.config.volume_mode ?? "admin",
            }
          : {}),
      }));
    } else if (!activeEvent && editMode) {
      setEditMode(false);
    }
  }, [activeEvent?.id, activeEvent ? activeEvent.status : null]);
  const [authUrl, setAuthUrl] = useState<{ account: string; url: string } | null>(null);
  const [redirectedUrl, setRedirectedUrl] = useState("");

  const create = useMutation({
    mutationFn: (body: unknown) => api.post("/api/admin/events", body),
    onSuccess: () => {
      setMessage("Veranstaltung angelegt.");
      queryClient.invalidateQueries({ queryKey: ["admin-events"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  const update = useMutation({
    mutationFn: (body: unknown) => api.put(`/api/admin/events/${activeEvent?.id}`, body),
    onSuccess: () => {
      setMessage("Veranstaltung gespeichert.");
      queryClient.invalidateQueries({ queryKey: ["admin-events"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  const updateConfig = useMutation({
    mutationFn: (body: unknown) => api.put(`/api/admin/events/${activeEvent?.id}/config`, body),
    onSuccess: () => {
      // refresh the events list so e.g. the gaming bonus dropdown picks up new min/max
      queryClient.invalidateQueries({ queryKey: ["admin-events"] });
      setMessage("Grenzwerte gespeichert.");
    },
    onError: (e: any) => setMessage(e.message),
  });

  const deleteEvent = useMutation({
    mutationFn: (id: number) => api.del(`/api/admin/events/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["admin-events"] }),
    onError: (e: any) => setMessage(e.message),
  });

  const finish = useMutation({
    mutationFn: (id: number) => api.post(`/api/admin/events/${id}/finish`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["admin-events"] }),
  });

  const startAuth = useMutation({
    mutationFn: (account: string) => api.get<{ account: string; authorize_url: string; redirect_uri: string }>(`/api/admin/spotify/authorize?account=${account}`),
    onSuccess: (data) => {
      // direct flow: open the Spotify authorize URL in a new tab; if the redirect
      // URI points at this server (LAN IP), /callback exchanges the code automatically.
      // the manual copy-back below remains as fallback.
      window.open(data.authorize_url, "_blank");
      setAuthUrl({ account: data.account, url: data.authorize_url });
    },
  });

  const deleteAuth = useMutation({
    mutationFn: (account: string) => api.del(`/api/admin/spotify/accounts/${account}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["spotify-status"] }),
    onError: (e: any) => setMessage(e.message),
  });

  const submitAuth = useMutation({
    mutationFn: (body: { account: string; redirected_url: string }) => api.post("/api/admin/spotify/authorize", body),
    onSuccess: () => {
      setAuthUrl(null);
      setRedirectedUrl("");
      queryClient.invalidateQueries({ queryKey: ["spotify-status"] });
    },
    onError: (e: any) => setMessage(e.message),
  });

  return (
    <div className="space-y-4" data-testid="event-admin">
      <Card>
        <h2 className="mb-2 text-lg font-semibold" data-testid="event-card-title">
          {activeEvent ? "Veranstaltung bearbeiten" : "Veranstaltung anlegen"}
        </h2>
        {/* MOD-368: two-column grid - labels in a max-content column, fields aligned in column 2;
            mobile stays single-column (label above field via contents); toggles span both columns */}
        <div className="grid gap-2 md:grid-cols-[max-content_1fr]" data-testid="event-form">
          <div className="contents">
            <label className="text-sm" htmlFor="event-name">Name</label>
            <Input id="event-name" placeholder="Name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-start">Startdatum</label>
            <Input id="event-start" type="datetime-local" placeholder="Startdatum" value={form.start_ts} onChange={(e) => setForm({ ...form, start_ts: e.target.value })} data-testid="event-start" />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-end">Enddatum</label>
            <Input id="event-end" type="datetime-local" placeholder="Enddatum" value={form.end_ts} onChange={(e) => setForm({ ...form, end_ts: e.target.value })} data-testid="event-end" />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-latest-add">Spätester Zugabetermin (optional)</label>
            <Input id="event-latest-add" placeholder="Spätester Zugabetermin (optional)" value={form.latest_add_time} onChange={(e) => setForm({ ...form, latest_add_time: e.target.value })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-playlist">Spotify-Playlist-ID oder Link</label>
            <Input id="event-playlist" placeholder="Spotify-Playlist-ID oder Link" value={form.active_playlist_id} onChange={(e) => setForm({ ...form, active_playlist_id: e.target.value })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-lat">Breitengrad</label>
            <Input
              id="event-lat"
              type="number"
              step="0.0001"
              placeholder="Breitengrad"
              value={form.location_lat}
              onChange={(e) => setForm({ ...form, location_lat: round4(e.target.value) })}
            />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-lng">Längengrad</label>
            <Input
              id="event-lng"
              type="number"
              step="0.0001"
              placeholder="Längengrad"
              value={form.location_lng}
              onChange={(e) => setForm({ ...form, location_lng: round4(e.target.value) })}
            />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="timezone-select">IANA-Zeitzone</label>
            <Select id="timezone-select" value={form.timezone} onChange={(e) => setForm({ ...form, timezone: e.target.value })} data-testid="timezone-select">
              {TIMEZONES.map((tz) => (
                <option key={tz} value={tz}>{tz}</option>
              ))}
            </Select>
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-budget-day1">Budget Tag 1 (Min)</label>
            <Input id="event-budget-day1" type="number" placeholder="Budget Tag 1 (Min)" value={form.budget_day1_min} onChange={(e) => setForm({ ...form, budget_day1_min: Number(e.target.value) })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-budget-following">Budget Folgetage (Min)</label>
            <Input id="event-budget-following" type="number" placeholder="Budget Folgetage (Min)" value={form.budget_following_days_min} onChange={(e) => setForm({ ...form, budget_following_days_min: Number(e.target.value) })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-max-song">Max. Songlänge (Min)</label>
            <Input id="event-max-song" type="number" placeholder="Max. Songlänge (Min)" value={form.max_song_min} onChange={(e) => setForm({ ...form, max_song_min: Number(e.target.value) })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-bonus-min">Bonus min (Min)</label>
            <Input id="event-bonus-min" type="number" placeholder="Bonus min (Min)" value={form.bonus_min_min} onChange={(e) => setForm({ ...form, bonus_min_min: Number(e.target.value) })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="event-bonus-max">Bonus max (Min)</label>
            <Input id="event-bonus-max" type="number" placeholder="Bonus max (Min)" value={form.bonus_max_min} onChange={(e) => setForm({ ...form, bonus_max_min: Number(e.target.value) })} />
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="reset-mode">Budget-Reset-Modus</label>
            <Select id="reset-mode" value={form.budget_reset_mode} onChange={(e) => setForm({ ...form, budget_reset_mode: e.target.value })} data-testid="reset-mode">
              <option value="additive">additiv (Rest bleibt erhalten)</option>
              <option value="hard_bonus_lost">hart, Bonus verfällt</option>
              <option value="hard_bonus_kept">hart, Bonus bleibt</option>
            </Select>
          </div>
          <div className="contents">
            <label className="text-sm" htmlFor="sunrise-source">Reset-Termin</label>
            <Select id="sunrise-source" value={form.sunrise_source} onChange={(e) => setForm({ ...form, sunrise_source: e.target.value })} data-testid="sunrise-source" className="max-w-full min-w-0">
              {RESET_MODE_OPTIONS.map((o) => (
                <option key={o.value} value={o.value} disabled={o.value === "mars" && !ephemerisAvailable}>
                  {o.label}
                </option>
              ))}
            </Select>
            {/* D-514: preview of the next reset term next to the dropdown ("-" when frozen) */}
            <div className="text-sm text-neutral-400 md:col-span-2" data-testid="reset-preview">
              Vorschau nächster Reset: {resetPreview.data?.ts ? formatDateTime(resetPreview.data.ts) : "–"}
            </div>
          </div>
          <div className="contents">
            {/* D-558: song-add mode dropdown, saved immediately via the config PUT route */}
            <label className="text-sm" htmlFor="add-mode">Zugabe-Modus</label>
            <Select
              id="add-mode"
              value={form.add_mode}
              onChange={(e) => {
                setForm({ ...form, add_mode: e.target.value });
                if (activeEvent) updateConfig.mutate({ add_mode: e.target.value });
              }}
              data-testid="add-mode"
              className="max-w-full min-w-0"
            >
              <option value="standard">Standard</option>
              <option value="bossfight">Bossfight-Boost</option>
              <option value="bleifuss">Bleifuß-Boost</option>
              <option value="vorbeben">Vorbeben-Modus</option>
              <option value="nachbeben">Nachbeben-Modus</option>
              <option value="good_night">Gute-Nacht-Geschichte-Modus</option>
              <option value="wake_up">Weckruf-Modus</option>
            </Select>
          </div>
          <div className="contents">
            {/* volume mode dropdown, saved immediately via the config PUT route */}
            <label className="text-sm" htmlFor="volume-mode">Lautstärke-Modus</label>
            <Select
              id="volume-mode"
              value={form.volume_mode}
              onChange={(e) => {
                setForm({ ...form, volume_mode: e.target.value });
                if (activeEvent) updateConfig.mutate({ volume_mode: e.target.value });
              }}
              data-testid="volume-mode"
              className="max-w-full min-w-0"
            >
              <option value="everyone">jeder</option>
              <option value="admin">nur Admin (Standard)</option>
              <option value="schedule">automatisch nach Zeitplan</option>
            </Select>
          </div>
          {form.volume_mode === "schedule" && activeEvent && <VolumeScheduleEditor eventId={activeEvent.id} />}
          <div className="contents">
            {/* block 12: fixed time only active in Bürokratenmodus (fixed) */}
            <label className="text-sm" htmlFor="reset-fixed-time">Feste Uhrzeit (hh:mm)</label>
            <Input
              id="reset-fixed-time"
              type="time"
              value={form.reset_fixed_time}
              disabled={form.sunrise_source !== "fixed"}
              onChange={(e) => setForm({ ...form, reset_fixed_time: e.target.value })}
              data-testid="reset-fixed-time"
            />
          </div>
          {/* MOD-368: each toggle gets its own full-width row */}
          <div className="md:col-span-2">
            <Toggle checked={form.add_after_sunrise} onChange={(v) => setForm({ ...form, add_after_sunrise: v })} label="Zugaben erst nach Sonnenaufgang" testId="add-after-sunrise" />
          </div>
          <div className="md:col-span-2">
            <Toggle checked={form.gaming_required} onChange={(v) => setForm({ ...form, gaming_required: v })} label="Gaming-Session erforderlich" testId="gaming-required" />
          </div>
        </div>
        <div className="mt-2">
          <Button
            onClick={() => {
              if (activeEvent) {
                setConfirmActiveSave(true);
              } else {
                create.mutate(form);
              }
            }}
            testId="event-create"
          >
            {activeEvent ? "Veranstaltung speichern" : "Veranstaltung anlegen"}
          </Button>
        </div>
        {message && <div className="mt-2 text-sm text-amber-400">{message}</div>}
      </Card>
      {confirmActiveSave && (
        // D-602: forced confirm dialog over the shared helper (text unchanged from window.confirm)
        <ConfirmDialog
          dialogKey="event-active-save"
          message="Achtung: Du änderst die AKTIVE Veranstaltung. Budgets, Reset-Zeiten und Grenzwerte wirken sich sofort auf alle Nutzer aus. Trotzdem speichern?"
          confirmLabel="Trotzdem speichern"
          onConfirm={() => {
            setConfirmActiveSave(false);
            update.mutate(form);
          }}
          onCancel={() => setConfirmActiveSave(false)}
        />
      )}

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Veranstaltungen</h2>
        <ul className="space-y-1 text-sm" data-testid="event-list">
          {events.data?.events?.map((e) => (
            <li key={e.id} className="flex items-center justify-between gap-2">
              <span>
                {/* MOD-356: playlist name (cached server-side), id only as fallback; link opens Spotify in a new tab */}
                {e.name}{" "}
                {/* MOD-369: status as colored badge instead of parenthesized plain text */}
                <span
                  data-testid={`event-status-badge-${e.id}`}
                  className={`rounded px-1 text-xs ${
                    e.status === "active" ? "bg-emerald-800" : e.status === "finished" ? "bg-amber-800" : e.status === "archived" ? "bg-indigo-800" : "bg-neutral-800"
                  }`}
                >
                  {e.status}
                </span>{" "}
                – Playlist{" "}
                <a
                  href={`https://open.spotify.com/playlist/${e.active_playlist_id}`}
                  target="_blank"
                  rel="noreferrer"
                  className="text-emerald-400 underline"
                  data-testid={`event-playlist-link-${e.id}`}
                >
                  {e.active_playlist_name || e.active_playlist_id}
                </a>
              </span>
              <span className="flex gap-2">
                {e.status === "active" && (
                  <Button variant="ghost" onClick={() => finish.mutate(e.id)} testId={`finish-${e.id}`}>
                    Abschließen
                  </Button>
                )}
                {e.status !== "active" && (
                  <>
                    <Button variant="ghost" onClick={() => deleteEvent.mutate(e.id)} testId={`delete-event-${e.id}`}>
                      Löschen
                    </Button>
                    <a
                      className="rounded px-2 py-1 text-xs bg-neutral-800 hover:bg-neutral-700"
                      href={`/api/admin/events/${e.id}/export?format=csv`}
                      data-testid={`export-event-${e.id}`}
                    >
                      Export CSV
                    </a>
                    <a
                      className="rounded px-2 py-1 text-xs bg-neutral-800 hover:bg-neutral-700"
                      href={`/api/admin/events/${e.id}/export?format=json`}
                      data-testid={`export-json-event-${e.id}`}
                    >
                      Export JSON
                    </a>
                  </>
                )}
              </span>
            </li>
          ))}
        </ul>
      </Card>

      <Card>
        <h2 className="mb-2 text-lg font-semibold">Spotify-Konten</h2>
        <div className="space-y-2 text-sm" data-testid="token-status">
          {/* both accounts are always rendered, even before first authorization */}
          {(["admin", "playback"] as const).map((account) => {
            const info: any = spotifyStatus.data?.accounts?.[account];
            return (
              // T8: wraps on narrow screens - status text can wrap, the button group
              // moves to its own line when space runs out
              <div key={account} className="flex flex-wrap items-center justify-between gap-2" data-testid={`account-${account}`}>
                <span className="min-w-0 break-words">
                  {account === "admin" ? "Admin-Konto" : "Wiedergabe-Konto"}:{" "}
                  {info?.has_tokens
                    ? `autorisiert (${info.spotify_display_name || info.spotify_user_id || "unbekannt"}${info.spotify_email ? `, ${info.spotify_email}` : ""}) am ${info.authorized_at}`
                    : "nicht autorisiert"}
                </span>
                <span className="flex flex-wrap gap-2">
                  <Button onClick={() => startAuth.mutate(account)} testId={`reauth-${account}`}>
                    Re-Auth
                  </Button>
                  {info?.has_tokens && (
                    <Button variant="danger" onClick={() => deleteAuth.mutate(account)} testId={`delauth-${account}`}>
                      Autorisierung löschen
                    </Button>
                  )}
                </span>
              </div>
            );
          })}
        </div>
        {authUrl && (
          <div className="mt-2 space-y-2" data-testid="reauth-dialog">
            <div className="break-all text-xs">{authUrl.url}</div>
            <Input placeholder="Redirected URL hier einfügen" value={redirectedUrl} onChange={(e) => setRedirectedUrl(e.target.value)} data-testid="redirected-url" />
            <Button onClick={() => submitAuth.mutate({ account: authUrl.account, redirected_url: redirectedUrl })} testId="submit-redirected">
              Code einlösen
            </Button>
          </div>
        )}
      </Card>
    </div>
  );
}
