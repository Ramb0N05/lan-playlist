# lan-playlist

> **AI notice:** This repository was generated with the assistance of an AI coding agent (Mistral AI, Vibe Code) and reviewed by the repository owner.

Self-hosted LAN playlist management for a multi-day LAN party: guests submit Spotify songs under a per-day time budget, a dedicated playback PC plays the shared playlist 24/7 via its own Spotify Premium account, and an admin monitors and controls everything.

Components:

- `backend/` - FastAPI backend (REST API, SQLite, scheduler, Spotify Web API client); serves the built frontend
- `frontend/` - React/TypeScript SPA (Tailwind, TanStack Query polling, recharts)
- `daemon/` - small Python daemon running directly on the playback PC (process supervision, OS-level media control, HTTP command listener)

Frontend polling (NFR-004): the public status (`/api/public/status`) is polled every **5 s** on Public Home and "Meine Übersicht" (D-506); in daemon mode the live data of the current song - position per heartbeat beat and new waveform blocks - arrives over the SSE stream `GET /api/public/status/stream` (first event: full snapshot, then `position`/`blocks` deltas, ping at least every 15 s), and only if that stream fails does the page fall back to the D-492 path of 1 s while `waveform_recording_needed: true`. The nav status poll is fixed at 5 s, the monitoring view at 2 s (D-483); stats, charts and the other admin views poll every 10 s. The song progress itself is interpolated locally per animation frame between events/polls (SSE event + receive time), so the display stays smooth without extra requests. The displayed position leads the server position by the **measured** end-to-end latency (D-521): every heartbeat beat carries the position observation timestamp (`position_ts`) plus RTT/clock-offset of the previous beat, the daemon also reports the measured duration of its `get_state()` call (`get_state_ms`, D-525 - the position is observed during that call), the backend adds it to the per-beat transport delay and sends the result as `latency_ms` with every SSE `position` event (and in the status as `current.latency_ms`); the frontend smooths it via EWMA (clamp 0..3000 ms) instead of the former fixed 500 ms lead (D-510), so the display covers the whole chain daemon-observation -> frontend and lags the real playback by at most ~200 ms once the measurement runs - while staying monotonic while playing (D-488) and without being clamped onto the newest waveform sample (D-525). Network load (LAN assessment): backend to daemon is about 3-6 KB/s of heartbeat traffic; client to backend at the 5 s poll with 10-15 clients is roughly 3-20 Mbit/s including the live waveform fields - **100 Mbit/s is sufficient for both segments, Gigabit is not required**. Covers come from the Spotify CDN, not through the backend.

LAN-only by design (NFR-001, NFR-002): do not expose the app to the internet, no tunnels, no public host mapping.

## Prerequisites

- Docker with the compose plugin on the server host
- A Spotify Developer app (https://developer.spotify.com/dashboard) with redirect URI `http://127.0.0.1:8000/callback` registered
- Exactly two Spotify accounts authorized in the app (Development Mode allowlist, max 5 users): the **admin account** and the **playback account**, both Spotify Premium
- The app owner must keep an **active Spotify Premium subscription** (Development Mode requirement): if the Premium subscription lapses, the app stops working (ANF-158)
- A playback PC in the same LAN with the official Spotify Desktop client installed
- On the playback PC (Linux), for the daemon's pip-installed D-Bus bindings (`pydbus`, `dbus-python`, `PyGObject`): a C compiler, `pkg-config` and the D-Bus/GObject-Introspection headers - `./daemon/install.sh` installs them automatically per distro when missing (Arch/CachyOS via pacman: `base-devel pkgconf dbus glib2 gobject-introspection cairo`; Debian/Ubuntu via apt: `build-essential pkg-config libdbus-1-dev libglib2.0-dev libgirepository1.0-dev libcairo2-dev`) and verifies `import dbus, pydbus` in the venv (smoke check, aborts with a clear message on failure)

## Setup

1. Clone the repository and change into it:
   ```bash
   git clone https://github.com/Ramb0N05/lan-playlist.git
   cd lan-playlist
   ```
2. Create the environment file and fill in the values:
   ```bash
   cp .env.example .env
   # edit .env: SESSION_SECRET, ADMIN_USERNAME, ADMIN_PASSWORD,
   # SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REDIRECT_URI
   ```
3. Start the app:
   ```bash
   docker compose up --build -d
   ```
   The app listens directly on the LAN port (default `8000`). On first start the backend creates the admin account from `ADMIN_USERNAME`/`ADMIN_PASSWORD` (ANF-130). If no user exists and these variables are missing, the app exits with a clear red error message.
4. Open the app in a browser: `http://<server-lan-ip>:8000`. Log in as the admin.
5. Authorize both Spotify accounts (ANF-150..152): in the AdminUI (tab "Veranstaltung") click **Re-Auth** for the admin account and the playback account. Copy the shown authorization URL into a browser, authorize, then copy the complete redirected URL (`http://127.0.0.1:8000/callback?code=...&state=...`) back into the dialog field and submit. The token status switches to authorized.
6. Create the event (name, start/end, location coordinates, timezone, playlist) in the AdminUI; the form is prefilled with the concept defaults (budget day 1 = 10 min, following days = 5 min, max song 8 min, bonus 2-5 min, add after sunrise on, gaming required on, reset mode additive).
7. Make sure the active playlist is **public** (the playback account is a different Spotify account, ANF-007).
8. Install the daemon on the playback PC (see below) and paste the device token.
9. In the AdminUI (tab "Monitoring" / devices) register the playback PC, rotate the device token once, and copy the shown plaintext token exactly once into the daemon config (ANF-080).

## Playback PC setup checklist (ANF-111)

On the playback PC, in the official Spotify Desktop client (logged in with the **playback account**):

- [ ] Repeat playlist (Repeat "Playlist"/"Alle") enabled
- [ ] Autoplay disabled
- [ ] Crossfade disabled
- [ ] PC energy saving / sleep mode disabled
- [ ] The active playlist is public and pinned

## Daemon installation (ANF-100, ANF-112)

The daemon runs **outside** the Docker container, directly on the playback PC.

Linux (systemd):

```bash
# single command, no sudo pip: creates a user-owned venv and installs the daemon
./daemon/install.sh
# The installer also writes a TOML config template if none exists
# (root: /etc/lan-playlist-daemon/config.toml, otherwise
#  ~/.config/lan-playlist-daemon/config.toml) and points the unit's
#  DAEMON_CONFIG at it. Edit it:
#    app_url = "http://<server-lan-ip>:8000"
#    device_token = "<token from AdminUI>"
#    spotify_executable_path = "/usr/bin/spotify"
#    restart_on_exit = true
#    listener_port = 9753
#    heartbeat_interval_sec = 1  # float, allowed range 0.5..30 (default 1)
# then start the service (the script prints the exact command):
#   sudo systemctl start lan-playlist-daemon
#   (first-time setup: sudo systemctl enable --now lan-playlist-daemon)
# The installer stops a running daemon before installing and deliberately does
# NOT start it again afterwards - start it manually as above.
# Uninstall: ./daemon/install.sh uninstall
```

The daemon reads its config as TOML (`DAEMON_CONFIG` env var, or
`./lan-playlist-daemon.toml`, or `~/.config/lan-playlist-daemon/config.toml`);
the old `DAEMON_*` environment variables still work as fallback.

Heartbeat protocol (ANF-107, adaptive interval D-502): the light beat carries
`playback`, `daemon_version` (the daemon's own version from `daemon/VERSION`, shown in
the admin daemon log as "Daemon-Version", D-500) and optional `log` entries
(acknowledged via `log_ack`). The beat interval adapts to the state: **0.5 s** while
playing AND a waveform recording is requested, the configured `heartbeat_interval_sec`
(default 1 s) while playing, **5 s** when idle; state changes still trigger immediate
(throttled) extra beats. After every playback report with a position the daemon sets
the capture anchor (position + monotonic timestamp) and invalidates it on playing/track
changes (D-501) - the capture thread derives each 100 ms block's index from the consumed
frame count plus the anchor basis instead of calling the (on Linux slow, multi-subprocess)
MPRIS `get_state()` per block, so no blocks are lost; a seek (> 500 ms deviation) snaps the
mapping to the new anchor (D-607: the index is `snap_basis + frames_since_snap /
BLOCK_FRAMES - 1`, strictly monotonic per read, no wall clock / FIONREAD in the index
path, so burst reads after a stall can no longer collide). In waveform mode
`daemon` (D-471/D-472) it additionally carries `waveform_samples` ((block_index, [l, r])
stereo pairs per 100 ms block since the last `waveform_ack`, acknowledged via
`waveform_ack` in the response, D-484). Since D-591 (protocol v2) the samples are sent
on EVERY beat while a track plays - there is no request gate in the daemon anymore; the
backend discards samples without an active recording session (D-592). Every beat also
carries `waveform_events`: the event list since the last beat - a `position` entry
(position + observation timestamp) plus `track_change` / `pause` / `play` / `shuffle` /
`loop` state changes (D-591, feeds the live display D-599). The backend answers with
`waveform_record_requested` as a structured object (D-591):
`{action: "start"|"stop", spotify_track_id, duration_ms, scope: "full"|"partial",
missing_blocks?, warmup: "warm"|"cold", analysis: {features, bpm, key}}`; `scope:
"partial"` carries `missing_blocks`, the block indices the recording still lacks, so
the daemon captures exactly those gaps; the legacy `mode` string (`initial` /
`full_revalidation` / `partial_refetch`, D-497) rides in parallel for one minor version
so old daemons keep working, and old backends' mode-only requests are still accepted
(missing fields fall back to the old behavior). `loopback_available` rides along in the
heavy payload. Additionally the
backend pushes a play start with a recording-needed waveform ACTIVELY to the daemon as
the listener command `waveform_record` (args identical to the heartbeat field:
`spotify_track_id`, `duration_ms`, `action`, `scope`, optional `missing_blocks`) via a
fire-and-forget background task - the daemon starts the capture immediately instead of
waiting for the next beat (D-516); the heartbeat field stays as refresh/fallback and the
`waveform_ack` semantics are unchanged. No broadcast/multicast - the
network assessment stays at ~3-6 KB/s backend<->daemon. Background tasks the backend
spawns from worker threads (record push, immediate watchdog tick, shuffle auto-disable)
run loop-safely (D-517): on the main event loop via `run_coroutine_threadsafe`, otherwise
in their own `asyncio.run` loop with a per-call `httpx.AsyncClient` - a shared client is
never used across event loops (that failed with "Event loop is closed"). While recording,
the beat additionally carries ONLY the evaluated analysis values `track_key` (0..11, C=0),
`track_mode` (1=major, 0=minor) and `bpm` (D-524) - never PCM or spectral data; the beat
that observes a track change/stop additionally carries `final_analysis` with the end values
recomputed from the FULL song accumulation (before the accumulation is reset), which the
backend stores on the previous song's recording row. Every beat also carries the latency
measurement fields `position_ts` (wall clock right after `get_state()`), `rtt_ms` and
`offset_ms` of the previous beat (D-521) plus `get_state_ms`, the measured duration of the
`get_state()` call (D-525).
Loopback capture (D-471/D-477): Windows via WASAPI loopback (sounddevice); Linux via a
subprocess chain of system tools - `pactl get-default-sink` resolves the default sink,
`parecord --raw --format=s16le --rate=44100 --channels=2 --device=<sink>.monitor` (or
`@DEFAULT_MONITOR@`) records its monitor as raw stereo PCM (D-484). This needs `pulseaudio-utils`
(PulseAudio) or `pipewire-pulse` (PipeWire, which speaks the Pulse protocol incl.
pactl/parecord); without those tools, without an audio server or without a monitor the
daemon stays in the defined no-loopback state (WARNING log, no waveform data sent).
Output latency compensation (D-538..D-540): the loopback PCM reaches the monitor later
than the player clock (player buffer + sink buffer + device-internal latency, e.g. a
wireless link), so without compensation the waveform sits too far to the right. The
daemon estimates the queryable part of that latency from the current default output
sink at startup, on every default-sink change (heavy beat) and once per play start,
and subtracts it before the block index is formed (`block_index_for_read`). Linux:
precedence `pactl` Latency field (`usec/1000`, source `pactl-latency`) ->
`node.max-latency` property `F/R` (`F/R*1000`, source `node.max-latency`) -> ALSA ring
buffer `api.alsa.period-size * api.alsa.period-num / rate` (source `alsa-ring-buffer`)
-> 0 (`none`); Windows: sounddevice `defaultHighOutputLatency` of the default render
device. The device-internal remainder that cannot be queried is covered by the optional
config key `waveform_latency_compensation_ms` (TOML, or env
`DAEMON_WAVEFORM_LATENCY_COMPENSATION_MS`; default 0, clamped 0..5000 ms, float) - set
it empirically by comparing the waveform against the progress bar (D-538). The effective
value (estimate + surcharge) is applied via `capture.set_output_latency_ms` and logged
in English at startup and on every change; existing recordings keep the old mapping, so
trigger the admin invalidation once to re-record.
Real loopback latency measurement (D-610/D-611): besides the queryable estimate, the
daemon measures the REAL loopback latency (what the monitor actually delays) with a
configurable method `waveform_latency_mode` (TOML key, env `DAEMON_WAVEFORM_LATENCY_MODE`;
`click` = short click via `paplay` into the default sink, onset measured in the monitor
record; `passive` = music onset at play start in the loopback; `lazy` = one time-to-first-
byte measurement at the first capture start, no re-measurement before the song end;
`hybrid` = time-to-first-byte at stream open plus click refinement before the song end;
`active` (default) = time-to-first-byte at monitor stream open, re-measured in the last
5 s before `duration_ms`). Measured once at daemon start and again shortly before the
song end; results are cached in `latency_state.json` (shared with the D-596 alsa-factor
cache) and logged. At a stop/track change the measured latency drives the tail-drain
duration (D-609: the drain runs BEFORE the anchor change with the OLD anchor and reads at
least the latency long; the stream stays open across the track change). With
`waveform_auto_latency` (TOML key, env `DAEMON_WAVEFORM_AUTO_LATENCY`, default `true`)
the measured latency REPLACES the correction completely (effective = measured, neither the
provider estimate nor `waveform_latency_compensation_ms` is added, log shows
`mode=auto source=measured(...)`); with `false` the legacy behavior applies
(estimate + surcharge, `mode=legacy`). The librosa analysis runs on its own worker
thread (D-608), so the capture read loop never stalls on analysis, and the capture
thread auto-restarts after a crash instead of waiting for the next play start (D-613).
Backend side, `WAVEFORM_ACK_MODE` (env, default `lazy`; `dominant` = legacy immediate
ack, `replay` = lazy plus an explicit `waveform_replay` marker on merge failure) controls
when `waveform_ack` is sent: with `lazy` (default since D-612) the ack for a batch rides
with the NEXT beat's response, only after that batch's merge committed; on merge failure no
ack is sent and the daemon resends the unacked blocks (lossless, since the daemon resends
`> last_ack` every beat anyway).
Pure ALSA setups are not a loopback source on their own (snd-aloop would need explicit
routing). `numpy` and `librosa` (ISC license, D-524) are **core Python dependencies** of the
daemon (evaluated key/BPM analysis of the PCM, see `daemon/daemon/analysis.py`) - they come
in automatically via `daemon/pyproject.toml` (install.sh, CI and the PyInstaller spec pick
them up from there; the spec uses `collect_all` for librosa/numba/llvmlite/scipy/soundfile).

The install script installs the console entry point into a venv that is
executable by the service user (`[project.scripts]` in
`daemon/pyproject.toml`; the unit runs as the logged-in desktop user and
the venv is never placed under `/root`) - otherwise systemd fails with
`status=203/EXEC`. The venv is created with `--system-site-packages` (kept in all installer
branches as an additional safety net), but the D-Bus Python bindings are now
installed **by pip directly into the venv** (`pydbus`, `dbus-python`,
`PyGObject` in the `[linux]` extra of `daemon/pyproject.toml`), so no system
packages `python-dbus`/`python-gobject` (Arch/CachyOS) or `python3-dbus`/
`python3-gi` (Debian) are required at runtime - the installer only needs the
build headers listed under Prerequisites. A smoke check verifies
`import dbus, pydbus` in the venv and aborts the install with a clear message
otherwise. If the daemon still logs the CLI fallback, re-run
`./daemon/install.sh` on a fresh venv.

Windows: build the onefile exe with PyInstaller (`pyinstaller daemon/daemon.spec` in `daemon/`), then run `lan-playlist-daemon.exe` with the same environment variables (or a `.env` file).

The daemon sends a heartbeat every `heartbeat_interval_sec` (default **1 s**, float, allowed range 0.5..30 s; TOML key `heartbeat_interval_sec` or env `DAEMON_HEARTBEAT_INTERVAL_SEC`, out-of-range values abort startup with a red error) to `POST /api/device/heartbeat` over ONE persistent `httpx.AsyncClient` per process (keep-alive, closed on shutdown, D-516) and listens for commands on `DAEMON_LISTENER_PORT` (default 9753), authenticated with the device token. The backend talks to the daemon over its own persistent `httpx.AsyncClient` as well (D-516). Light beats carry only the process status and playback (playing, title, artist, position_ms); the heavy fields (audio devices, default device, listener address) are sent every 30th beat, on address change, or when the backend asks for them (HTTP 409). On Linux the playback position is read from MPRIS via a busctl -> gdbus -> dbus-send fallback chain. MPRIS control and status/metadata use the first available D-Bus variant - pydbus, dbus-python (system packages `python-dbus` on Arch/CachyOS / `python3-dbus` on Debian, plus `python-gobject` / `python3-gi`) - and fall back to the CLI tools `busctl`/`gdbus`/`dbus-send` only when no Python binding is importable (the installer's `--system-site-packages` venv keeps the system bindings visible; a venv without system site-packages hides them); the start log names the active variant. If no binding and no CLI tool are available, the error message names both package name pairs and the diagnosed cause.

Supported daemon commands (POST /command on the listener port, `X-Device-Token` header): `play`, `pause`, `volume` (args `{"percent": 0-100}`, Spotify stream axis: pactl sink-input of the Spotify process on Linux, the per-app CoreAudio session of spotify.exe on Windows), `device_volume` (args `{"percent": 0-100}`, default output device axis: on Linux `pactl get-default-sink` followed by `pactl set-sink-volume <sink-name> <percent>%` - the sink is identified by its symbolic name, see pactl(1) https://man.archlinux.org/man/pactl.1, also under PipeWire's pactl compatibility https://docs.pipewire.org/page_module_protocol_pulse.html; on Windows `IAudioEndpointVolume.SetMasterVolumeLevelScalar` on the default render endpoint via pycaw's `AudioUtilities.GetSpeakers().EndpointVolume`, https://andremiras.github.io/pycaw/), `open_playlist`, `client_start`, `client_restart`, `list_devices`, `set_device`.

Audio devices (`list_devices`) are reported with a stable `id` and a friendly display `name`: on Linux the id is the **sink name** (not the volatile index - `pactl set-default-sink` accepts the name) and the name is built from the full `pactl list sinks` properties as `{device.product.name} {device.profile.description}`, falling back to `device.description`, then to the sink name; `is_default` comes from `pactl get-default-sink`. On Windows the id is the endpoint id and the name is the endpoint's `FriendlyName`. The heartbeat's `audio_devices`/`default_device` fields carry the same id/name values, and `default_device` references the id. The monitoring dropdown shows only the display name and sends only the `id` to `set_device`.

The client is always started in the **active graphical session**, as the **logged-in session user** (never as the daemon's service user), so its window is visible: on Linux via the session environment of the active logind session (`loginctl show-seat seat0` / `show-session`: `XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`, plus `DISPLAY`, `WAYLAND_DISPLAY` and `XAUTHORITY` taken from the real session - the session leader's environment via `/proc/<Leader>/environ`, otherwise the `Xauthority` file in `$XDG_RUNTIME_DIR` or `~/.Xauthority`; `WAYLAND_DISPLAY` is never guessed). X11 clients such as the Spotify desktop app (CEF, runs through XWayland under Wayland) therefore get a valid X cookie. The child process is started with the session user's UID. If the client dies immediately after start (same error twice in a row), the supervisor throttles restarts for 60 s and reports `start_throttled` in the heartbeat instead of looping. On Windows the start uses `WTSGetActiveConsoleSessionId` -> `WTSQueryUserToken` -> `CreateProcessAsUserW` (services otherwise run isolated in session 0). Without an active graphical session no start attempt is made and the commands answer `{"ok": false, "error": {"code": "no_active_session"}}`.

On Linux the OS volume command (`volume`) runs `pactl` with that same session environment (the PipeWire/Pulse server socket lives in the session user's `$XDG_RUNTIME_DIR`), finds the Spotify stream in the full `pactl list sink-inputs` output via `application.process.binary` / `application.name` and sets `set-sink-input-volume`. Distinct error codes: `no_audio_server` (audio server unreachable) and `no_sink_input` (no Spotify sink input), surfaced in the Admin UI.

Daemon and backend logs travel to the Admin UI **via the heartbeat**: the daemon keeps an in-memory ring buffer (500 entries, monotonic `seq` + `boot_id` per daemon start; the device token is redacted before buffering, so it is never logged or transported). Each light beat optionally carries a `log` field with all entries since the backend's last `log_ack` (max 100 per beat); the backend stores them per device (1000 entries, deduplicated by `boot_id`+`seq`, outside `last_report_json`) and answers with `log_ack`. The backend also keeps a ring buffer of its own logs (1000 entries). Admin UI tabs **Backend-Log** and **Daemon-Log** (`GET /api/admin/logs/backend?limit=N` / `GET /api/admin/logs/daemon?limit=N`, permission `audit.view`) poll these endpoints and show timestamp, level (ERROR red, WARNING orange), logger and message. The Audit-Log shows concrete payload details per action (command/channel/args for `playback_command`, key old -> new for `config_change`, title/artist/user or "privilegiert" for `song_add`); secrets (tokens, passwords, session values) are redacted everywhere - in audit payloads, API responses and log lines. Child-process output (e.g. the Spotify client's stderr, such as an X authorization error) is piped into the same daemon log ring buffer and shows up in the **Daemon-Log** tab as WARNING lines tagged with the process name.

Monitoring shows the current song on both the public start page and the admin monitoring tab from one merged playback state (fresh daemon report primary, watchdog/web-API snapshot fallback, DB-only): title and artist are never a raw track id - with no title the view shows "Zurzeit läuft kein Song". The monitoring actions contain exactly **one** volume slider in its own full-width block above the Web API / Daemon action groups, bound to the selected channel: **Web API (Spotify-Connect)** sends `POST /api/admin/playback/webapi/volume`, **Daemon – Spotify** sends the daemon command `volume` (Spotify sink-input / per-app session), **Daemon – Audiogerät** sends the daemon command `device_volume` (default output device); the slider controls immediately on every value change (mouse drag, keyboard arrows, touch) - the first change sends at once and further changes within a 150 ms window are coalesced to the latest value, with the final value guaranteed to be sent within at most 150 ms; it remembers the last value per channel, fires no request on a channel switch, and is disabled when the selected channel is unavailable (no playback account / no daemon heartbeat).

## Pre-event checklist (NFR-015)

- [ ] Both Spotify tokens valid (refresh tokens expire 6 months after the original authorization, ANF-151)
- [ ] Active playlist set and **public** (ANF-006, ANF-007)
- [ ] Playback PC checklist (ANF-111) done
- [ ] Daemon connected (last heartbeat visible in Monitoring, ANF-107)
- [ ] Sunrise source selected (api with local fallback, or local, ANF-013)
- [ ] Event window, budgets, gaming/bonus config reviewed (ANF-070, ANF-071)

## Waveform sources (D-470)

Song cards can show a waveform background. The source is configured via `WAVEFORM_SOURCE` (see `.env.example`):

- `daemon` (default since D-490): recorded by the daemon via loopback capture of the default output on the playback PC (D-471..D-473, D-477), transported inside the heartbeat as 100 ms stereo blocks (D-484). No Spotify quota needed; requires loopback access: WASAPI loopback on Windows, on Linux `parecord`/`pactl` from `pulseaudio-utils` (or `pipewire-pulse` on PipeWire systems) recording the default sink's monitor. Without data the cards render no waveform at all (D-485).
- `api`: fetched from Spotify `GET /v1/audio-analysis/{track_id}` (D-453). **Only works with a Spotify business account with extended quota** - with a normal Premium account this endpoint answers a permanent 403, waveforms stay empty and are retried after 24 h.
- `off`: no waveforms at all - the frontend renders neither wave nor placeholder.

`/api/public/status` reports the active mode as `waveform_source`. In `daemon` mode a growing recording appears live on the current song's card - the raw 100 ms blocks via the SSE stream `GET /api/public/status/stream` (D-506; `waveform_live` carries `[l, r]` pairs per 100 ms slot, D-484/D-473) or via the 5 s status poll; finished recordings (complete/partial) are served as 100 ms stereo values via `GET /api/public/waveforms`, and a partial recording that started mid-song keeps its original offset - the slots before the first recorded one are null gaps, so the wave does not slide to the card start after a reload (D-481). Legacy 1 s mono recordings (pre-D-484) are upsampled 10x on read, so they keep displaying unchanged.

Card rendering (D-504, D-526): the upper card half shows the left channel, the lower half the right channel over the same raw 100 ms block indices (synchronized stereo halves, each mapped to 0..50 of the 100-high viewBox). The raw 100 ms capture blocks are always displayed as-is - no 500 ms merge and no short-song gate (D-485/D-491 display merge removed); the api mode keeps its 300 buckets upmixed to both halves. D-526: the layout is computed in device pixels (`frontend/src/lib/waveformLayout.ts`): with container width W CSS px, device pixel ratio dpr and n blocks, the viewBox is `0 0 W_dev 100` with W_dev = floor(W x dpr) (1 viewBox unit = 1 device pixel), so the viewBox never depends on the CSS width. Column pitch p = W_dev / n; when p < 2 the blocks are aggregated with factor k = ceil(2 / p) (column value = per-channel maximum of the covered blocks, all-null columns render nothing, D-481). Column boundaries x_c = round(c x W_dev / m) are integer, bar c spans [x_c, x_{c+1} - 1] and the gap behind every bar is exactly 1 device pixel = 1/dpr CSS px in BOTH render paths (rects and the path fallback) - identical for every bar at every card width, no fractional-pitch moire. `shape-rendering="crispEdges"` keeps the edges sharp; a ResizeObserver plus a devicePixelRatio media query recompute the layout per card on the next animation frame. Bar opacity is 50% (40..60%), clearly visible in every design while the waveform stays z-0 behind the text. If a visible page would exceed 50,000 SVG nodes from waveform bars, the bars switch to path rendering (one path per channel half, same geometry from the same layout function). Newly appearing bars grow in over 300 ms (`waveform-bar-in` keyframe, anchored at the card midline), growing bars are smoothed by the height/y transition; without data the card renders no waveform at all - identical to mode `off` (no placeholder wave, no hint).

In `daemon` mode an admin can mark a song's stored waveform for re-recording: the 〰 button per song in the playlist admin (visible only in `daemon` mode, soft danger look) calls `POST /api/admin/playlist/songs/{song_id}/waveform/invalidate` (permission `playlist.edit`, audit action `waveform_invalidate`, D-487). The playlist admin heading row also has a 📊 button (D-605) that clears all play stats of the active event after a confirm dialog via `POST /api/admin/playlist/play-stats/clear` (plays and partial plays of every song to 0, audit action `play_stats_clear`, D-601); the emerald ⇄ button syncs the playlist manually. The row gets status `invalidated` - the old wave stays stored and visible until the song plays again; when the next recording of that song STARTS (play start), the row is reset immediately (blocks cleared, status `growing`, D-522), so from the next status read on the card shows only the new blocks - without a reload.

Capture start (D-527): the loopback capture stream is opened as soon as the daemon observes the first `playing` beat and stays open while the track plays, so an uninterrupted play captures >= 95% of the 100 ms blocks INCLUDING the leading blocks 0..k (with a cold stream opened only on the record request, the first captured index was floor((get_state + RTT + stream open + margin)/100 ms) >= 3, so the leading blocks were lost - measured 96.4..98.0% coverage cold vs >= 99.6% warm). Admins can verify the stored coverage per track of the active event read-only via `GET /api/admin/playlist/recordings/diagnose` (permission `playlist.view`): status, recording_plays, stored/expected blocks and the missing-block intervals per track.

Recording passes (D-497): each track is recorded in up to four passes, counted in `recording_plays`: play 1 `initial` (full capture), play 2 `full_revalidation` (full re-capture; per block the new values are compared against the stored ones - deviations <= 0.25 are corrected, larger deviations or still-missing blocks set `revalidation_pending`, which keeps the track at this stage), play 3 `partial_refetch` (only the missing blocks via `missing_blocks`), from 3 finished plays on the recording is frozen (no more record requests). A play that is mostly silence (>= 90% of blocks below the 0.02 RMS floor) or noise (dynamic range p90-p10 <= 0.01 - essentially flat - at a mean level >= 0.03, D-522) is discarded entirely and does not count as a recording play; quiet but structured music AND loud mastered songs (small but real 100 ms RMS dynamics above 0.01) are kept. In every mode (including `full_revalidation`) the delivered blocks are merged into the row, acked (`waveform_ack`) and published as SSE `blocks` delta live during the play (D-522); `full_revalidation` additionally compares the held samples against the stored values at play end.

Key and BPM (D-528, aendert D-524/D-519/D-499/D-505/D-511): the **daemon** evaluates tonality and tempo from the loopback PCM with **librosa** (`daemon/daemon/analysis.py`). Key: per captured 100 ms block a 12-dim chroma vector (`librosa.feature.chroma_stft`, n_fft 4096, hop 512) is accumulated as a sum over the whole song (plus a rolling 30 s window for the live estimate) and scored (Pearson) against a fixed 2:1 weighted ensemble of the 24 Krumhansl-Schmuckler and Temperley-Kostka-Payne profiles - measured on the 24-tonality synthetic corpus (24/24) and four real reference songs (3/4 exact; the remaining deviation is the known relative-key ambiguity of chroma template matching, pinned in the test, not tuned). BPM: the onset-strength envelope (`librosa.onset.onset_strength`, hop 512) is computed CONTINUOUSLY across the 100 ms block boundaries via a fixed 2 s PCM ring (per-block isolated onsets lose the flux frame at every block boundary), `librosa.beat.beat_track` gives the base tempo and the metrical level (b, 2b, b/2, 3b/2, 2b/3) is resolved by autocorrelation strength over the whole 60..200 BPM range - the fundamental is the highest-BPM candidate reaching 90% of the strongest candidate's strength, selected by strength, not by proximity to 120 BPM. No song-length PCM is kept - only the fixed ring, the chroma sum and the onset envelope are accumulated (the capture read stays the only audio source). Live estimates refresh every 1 s of audio (after at least 10 s of non-silent audio) from the rolling window; at a track change/stop the END values are recomputed from the full-song accumulation and sent once as `final_analysis` with the change beat, stored on the previous song's recording row. Reference fixtures for validation (not tuning): four real tracks are downloaded manually into `daemon/tests/fixtures/audio/` (gitignored, never committed; the two m4a/AAC files are decoded to PCM via `ffmpeg` in the test setup, originals untouched); the tests skip cleanly when a file or ffmpeg is missing and assert key/mode plus BPM within +-2 against the Spotify-reference manifest in `daemon/tests/test_analysis.py`. Only these evaluated values travel in the heartbeat and are stored per recording (`track_key`, `track_mode`, `bpm`); the backend never estimates them anymore. The status/SSE stream exposes the live values as `waveform_key`/`waveform_bpm` for the current song (also in the SSE `blocks` delta), and `GET /api/public/waveforms` serves the `keys`/`bpms` maps in daemon mode; the cards show the Camelot key badge before the BPM badge at the right end of the waveform on desktop (`{row}-waveform-key`, `{row}-waveform-bpm`), the song detail dialog inside the waveform area on all viewports (`song-detail-waveform-key`, `song-detail-waveform-bpm`, D-512/D-515). In mode `api` the tonality instead comes from Spotify `GET /v1/audio-features` (D-515, gated to api mode only by D-518 - in daemon mode that endpoint is never called); in mode `off` there is no badge. `waveform_blocks_collected` is the frontier of the current play (highest block index delivered in this play + 1, 0 without a recording session), not the stored row length (D-503, aendert D-498); since D-525 it is only a lower-bound helper (`waveformFloorMs`) - the displayed position is NOT clamped onto the newest waveform block and may lie slightly before the last received waveform sample. In the song detail dialog the waveform sits directly under the cover (D-500).

Track metrics (D-549): in `daemon` mode the backend computes per-song metrics from the raw 100 ms `[l, r]` RMS blocks only (never from normalized display values): `median_dbfs` (median of the per-block dBFS values `20*log10((l+r)/2)` of the non-silent blocks, fallback: median over all present blocks), `dynamics_db` (p90-p10 of those dBFS values), `silence_share` (share of blocks below the 0.02 RMS floor), `intro_peak_db` (max dBFS of the first 5 s / blocks 0..49) and the integer `energy_score` 0..100 (`clamp(round(70*clamp((median_dbfs+60)/60,0,1) + 30*clamp(dynamics_db/40,0,1) - 20*silence_share), 0, 100)` - louder and more dynamic songs score higher, more silence scores lower). They are recomputed in full from the stored raw blocks after every sample merge (live), at finalize and after every full revalidation, and mirrored to the track cache (per-field median over the measurement history across revalidation runs; the history is dropped once the recording is complete and only the latest value remains). They are exposed DB-only as `waveform_energy` on the current song in `/api/public/status`/SSE and as the `energies` map in `/api/public/waveforms` (daemon mode). The frontend shows the energy as a ⚡ badge between the dBFS and the key badge (cards: `{row}-waveform-energy`, desktop only; song detail dialog: `song-detail-waveform-energy`, all viewports; D-550); the current song's badges pulse while recording (D-544). Songs with persisted per-block feature flags (D-570) get the energy score adjusted: tekk flags (zaag/triplet_kick/reverse_bass) shift it by up to 10 points (D-571), `metal_wall` boosts it by up to 15 points monotone in the metal share with a hard cap at 95 (D-600) - so metal songs show a distinctly high energy badge.

Shuffle modes (D-551..D-557): `POST /api/admin/playlist/shuffle` takes an optional body `{"mode": ...}` (`random` default, invalid value -> 422) and shuffles via the same two-phase transfer (DB order first, then the Spotify transfer with the pending marker). The playlist admin shows one button per mode (German labels, testids `{mode}-shuffle-button`): `camelot` (harmonic chain - each successor within +/-1 Camelot number of the previous, keys from the daemon recording in daemon mode / audio-features cache in api mode), `bpm_arc` (DJ-set arc: ascending windows of 3 songs, then a valley; 75 ~ 150 BPM counts as octave-equivalent), `energy` (2-opt local search minimizing the sum of neighbouring energy-score differences), `level_gate` (correction passes swapping neighbour pairs whose median dBFS differ by more than 6 dB), `moshpit` (maximum contrast: largest octave-aware BPM jump plus largest Camelot distance), `grumpy` (anti-DJ: greedily largest Camelot jumps; the audit payload carries the objective value as proof). Songs never played yet (no plays/partials) are treated neutrally and listed in the result's `coldstart` field; after their first play the real values are used. Auto-shuffle stays plain `random`. All modes are deterministic for an injected rng (tests).

Add modes (D-558/D-559): the song-add position is configurable per event via `add_mode` (dropdown "Zugabe-Modus" in the event admin, testid `add-mode`; persisted through `PUT /api/admin/events/{id}/config` with a `config_change` audit entry, exposed by `GET /api/admin/events`). Values: `standard` (append at the end, default), `bossfight` (a new song whose `intro_peak_db` is the highest among all unplayed songs jumps to the front of the unplayed block; without a recording it has no intro peak yet and lands at the end for now), `bleifuss` (directly after the currently playing song, position 1 when nothing plays/pauses), `vorbeben`/`nachbeben` (directly before/after the song with the highest `energy_score` of the whole playlist), `good_night`/`wake_up` (directly before/after the lowest energy; ties -> first position; no energy data -> end). After the Spotify append the DB positions are shifted accordingly and the sync-pending marker makes the watchdog transfer the new order - no extra Spotify calls per position.

## Backup

SQLite only (NFR-003): stop the container and copy the volume file:

```bash
docker compose stop app
cp -r /var/lib/docker/volumes/lan-playlist_lan-playlist-data/_data/app.db ./app.db.backup
docker compose start app
```

## Development

```bash
cd backend && pip install -e ".[test]" && python -m pytest      # backend tests (Spotify mocked)
cd daemon && pip install -e ".[test]" && python -m pytest       # daemon tests (platform mocked)
cd frontend && npm install && npm run build                     # frontend build (vite)
```

All automated tests run in GitHub Actions in a single `ci` workflow (`.github/workflows/ci.yml`), triggered on push/PR to `main`; no test ever calls the real Spotify API:

- `backend-tests` / `daemon-tests`: pytest with the Spotify API and platform calls mocked
- `frontend-build`: `npm ci` + `vite build`, uploads the `frontend-dist` artifact
- `chromium-dom-checks` (needs `frontend-build`, runs only when `frontend/**`, `backend/**` or `pytest.ini` change): downloads `frontend-dist`, installs the backend test deps from `backend/pyproject.toml` (pip-cached) plus selenium, and drives headless Chromium through `frontend/tests/ui_dom_check.py`; screenshots are uploaded as the `ui-screenshots` artifact on failure

## Calibration datasets and references (D-582, final run D-590)

The daemon's key/BPM analysis (`daemon/daemon/analysis.py`) is calibrated offline against four corpora (see `calibration_report.md` and `daemon/tools/`); all audio is processed **in-memory only** (zip/tar members via `BytesIO`, ffmpeg decode via pipe) and never written to disk or committed - the local download cache `calibration_cache/` is gitignored:

- Own calibration archive (16 hardstyle/metal tracks with `feature_manifest.json`: expected Camelot key, `spotify_bpm`, `bpm_tendency`, flag ground truth)
- GiantSteps+ EDM Key Dataset: Faraldo, C., et al. "GiantSteps+ EDM Key Dataset", Zenodo, DOI [10.5281/zenodo.1095691](https://doi.org/10.5281/zenodo.1095691), CC BY-SA 4.0 (600 two-minute EDM excerpts with key and BPM labels)
- GTZAN (1000 30 s excerpts, 10 genres): key labels by Li, T. and Chan, A. B. (City University of Hong Kong, http://visal.cs.cityu.edu.hk/downloads/#gtzankeys); tempo labels after Lerch (mir-datasets list, http://www.marsyas.info/tempo/)
- Extended Ballroom: Marchand, U. and Peeters, G., "The Extended Ballroom Dataset", ISMIR 2016 Late-Breaking Session (4180 30 s previews, 13 dance styles, annotated tempo); Knees, P. et al. (2015), ISMIR, 364-370 (Ballroom tempo annotations)
- Key-profile templates: Krumhansl & Kessler (1982) and Temperley, Kostka & Payne (1999); Faraldo (2017) for the EDM key-dataset methodology

The four song-feature flags (zaag, triplet_kick, reverse_bass, metal_wall, D-569/D-586..D-589) were calibrated on the own archive; the final full-corpus run incl. a held-out validation split, per-flag P/R/F1 and the BPM/key Soll/Ist table are documented in `calibration_report.md` (section D-590). On the queue and "Meine Songs" pages a per-user toggle next to the list heading (D-603, persisted server-side via `PUT /api/me/features-visible`) shows or hides the feature-group icons on the cards; the per-block flag tints and tooltips always stay visible.

## License

0BSD - see [LICENSE](LICENSE).
