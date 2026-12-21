# lan-playlist

> **AI notice:** This repository was generated with the assistance of an AI coding agent (Mistral AI, Vibe Code) and reviewed by the repository owner.

Self-hosted LAN playlist management for a multi-day LAN party: guests submit Spotify songs under a per-day time budget, a dedicated playback PC plays the shared playlist around the clock via its own Spotify Premium account, and an admin monitors and controls everything from a web UI. The app runs as a single Docker container on a LAN server and is not exposed to the internet.

Components:

- `backend/` - FastAPI backend (REST API, SQLite, scheduler, Spotify Web API client); serves the built frontend
- `frontend/` - React/TypeScript single-page app (Vite, Tailwind, TanStack Query, recharts)
- `daemon/` - small Python daemon running directly on the playback PC (supervises the Spotify client, OS-level media control such as play/pause and both volume axes, HTTP command listener)

## Features

- **Song queue with budgets:** every guest gets a per-day time budget (configurable per event, with a bonus system and optional gaming requirements). Submitted songs land in a shared Spotify playlist; the app tracks how much budget each user has consumed.
- **Automatic playback:** the playback PC plays the shared playlist around the clock. The daemon keeps the Spotify client running, opens the playlist and reports playback state; the backend can also control playback through the Spotify Web API (play/pause, volume, device selection).
- **Volume control with modes:** the public start page has a volume slider whose behavior depends on the event's volume mode: "everyone" lets every guest change the volume, "admin" (default) restricts it to logged-in users with the volume permission, and "schedule" makes it read-only while a scheduler sets the volume automatically from a configurable time curve. The channel (Spotify Web API, daemon output device, daemon Spotify app) is chosen once in the monitoring view and applies to all volume changes; the monitoring view also shows the current volume.
- **Live view:** the public start page shows the current song, progress and queue; the admin monitoring tab adds playback control, device management and daemon/backend/daemon logs.
- **Waveforms:** song cards can show a waveform background, recorded by the daemon via loopback capture of the playback PC (no Spotify quota needed) or fetched from the Spotify API; cards also show energy, musical key and BPM badges evaluated from the recorded audio.
- **Statistics and export:** an admin statistics tab shows per-user consumption, adds per day and API-call curves; event data can be exported as CSV or JSON after the event ends.
- **Roles and permissions:** a granular permission matrix with custom roles; the admin role has all permissions.
- **Shuffle and add modes:** several shuffle modes (random, harmonic key chain, BPM arc, energy-smoothed, level-gated, maximum contrast, anti-DJ) and configurable song-add positions (append, front, right after the current song, and more).

## Architecture and data flow

The backend exposes a REST API and serves the built frontend from the same container; state lives in a single SQLite file inside a Docker volume. The public pages poll the status every 5 s and additionally receive live updates (playback position, new waveform blocks) over a server-sent events stream, so the progress display stays smooth without extra requests. The daemon on the playback PC sends a heartbeat about once per second and receives commands on its own listener port; both directions are authenticated with the device token. Traffic stays small (a few KB/s between backend and daemon), so a 100 Mbit/s LAN is sufficient; song covers are loaded from the Spotify CDN directly by the browsers, not through the backend.

## Plugins

The app supports plugins: Python plugins for the backend and the daemon (feature detectors, event hooks, extra admin endpoints) and JavaScript bundles that add tabs to the admin UI. Plugins live as zip packages or unpacked directories in a dedicated plugins volume (`PLUGINS_DIR`, default `/app/plugins` in the container) and are managed from the admin UI's "Plugins" tab (upload, enable/disable, version pin, push to a playback PC, per-plugin config). Optional ed25519 signatures protect packages when a signing public key is configured. Every plugin can carry its own configuration (editable as JSON in the "Plugins" tab); changes are stored by the backend and automatically pushed to the connected playback PC, so the daemon picks them up without a restart. The five built-in audio feature detectors ship as read-only plugins (marked "eingebaut" in the tab - they can be enabled/disabled and configured, but not deleted or pinned) and draw their color and icon from the plugin itself: zaag, triplet kick, reverse bass, metal wall and microwave. `plugins/example/queue-guardian/` is a complete worked example (queue blocklist via event hook plus an admin tab); it is only a copy template and is never loaded automatically - copy it into the plugins volume (or upload it as a zip) to use it.

## Configuration

All runtime configuration happens through environment variables: copy `.env.example` to `.env` and fill in the required values (see Setup). The essential variables are:

- `SESSION_SECRET` - signs the session cookies (generate a long random string)
- `ADMIN_USERNAME` / `ADMIN_PASSWORD` - first-run admin account
- `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` / `SPOTIFY_REDIRECT_URI` - Spotify developer app credentials
- `DATABASE_URL` - defaults to a SQLite file inside the container volume
- `APP_HOST` / `APP_PORT` - listen address, default `0.0.0.0:8000`

Optional variables (session lifetime and idle timeout, login rate limiting, Spotify rate-limit guards, waveform source and ack mode, play-confirmation threshold) are documented as comments at the end of `.env.example` and all have built-in defaults. The daemon on the playback PC has its own TOML config file and reads no environment variables - see the daemon section below.

## Prerequisites

- Docker with the compose plugin on the server host
- A Spotify Developer app (https://developer.spotify.com/dashboard) with the redirect URI `http://127.0.0.1:8000/callback` registered
- Two Spotify accounts authorized in the app (development mode allowlist, max 5 users): the **admin account** and the **playback account**, both Spotify Premium
- The app owner must keep an **active Spotify Premium subscription** (development mode requirement); if it lapses, the app stops working
- A playback PC in the same LAN with the official Spotify desktop client installed
- On the playback PC (Linux): a C compiler, `pkg-config` and the D-Bus/GObject headers for the pip-installed D-Bus bindings - `./daemon/install.sh` installs them automatically per distro when missing (Arch/CachyOS: `base-devel pkgconf dbus glib2 gobject-introspection cairo`; Debian/Ubuntu: `build-essential pkg-config libdbus-1-dev libglib2.0-dev libgirepository1.0-dev libcairo2-dev`)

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
   `SESSION_SECRET` signs the session cookies - generate it with `python -c "import secrets; print(secrets.token_hex(32))"`. All other settings in `.env.example` are optional and have defaults.
3. Start the app:
   ```bash
   docker compose up --build -d
   ```
   The app listens directly on the LAN port (default `8000`). On first start the backend creates the admin account from `ADMIN_USERNAME`/`ADMIN_PASSWORD`; if no user exists and these variables are missing, the app exits with a clear error message.
4. Open the app in a browser at `http://<server-lan-ip>:8000` and log in as the admin.
5. Authorize both Spotify accounts: in the admin UI (event tab) click **Re-Auth** for the admin account and the playback account, copy the shown authorization URL into a browser, authorize, then copy the complete redirected URL (`http://127.0.0.1:8000/callback?code=...&state=...`) back into the dialog and submit. The token status switches to authorized.
6. Create the event (name, start/end, location, timezone, playlist) in the admin UI; the form is prefilled with sensible defaults for budgets, maximum song length and bonuses.
7. Make sure the active playlist is **public** (the playback account is a different Spotify account).
8. Install the daemon on the playback PC (see below).
9. Register the playback PC in the admin UI (monitoring/devices), copy the shown device token exactly once into the daemon config.

## Event configuration

Each event carries its own configuration, editable in the admin UI: the per-day time budget for day one and the following days, the maximum song length, the bonus range and bonus per day, whether songs may be added only after sunrise (with a selectable sunrise source, or a fixed reset time) and whether a gaming session is required before adding. The song-add position mode controls where new songs land in the queue (append at the end by default, or special positions such as directly after the current song). Admin actions that change the configuration are recorded in an audit log with old and new values, and reversible changes can be reverted from the audit log.

## Playback PC checklist

In the official Spotify desktop client on the playback PC, logged in with the **playback account**: repeat playlist enabled, autoplay disabled, crossfade disabled, PC energy saving/sleep disabled, active playlist public and pinned.

## Daemon installation

The daemon runs **outside** the Docker container, directly on the playback PC.

Linux (systemd):

```bash
# single command, no sudo pip: creates a user-owned venv and installs the daemon
./daemon/install.sh
# The installer also writes a TOML config template if none exists
# (root: /etc/lan-playlist-daemon/config.toml, otherwise
#  ~/.config/lan-playlist-daemon/config.toml). Edit it:
#    app_url = "http://<server-lan-ip>:8000"
#    device_token = "<token from the admin UI>"
#    spotify_executable_path = "/usr/bin/spotify"
#    restart_on_exit = true
#    listener_port = 9753
#    heartbeat_interval_sec = 1  # float, allowed range 0.5..30 (default 1)
#    (all other keys are optional and commented in the generated template)
# then start the service:
#    sudo systemctl enable --now lan-playlist-daemon
# Uninstall: ./daemon/install.sh uninstall
```

The daemon reads its configuration exclusively from a TOML file - no environment variables. Fixed search order (first existing file wins): `./lan-playlist-daemon.toml` (working directory), `/etc/lan-playlist-daemon/config.toml`, `~/.config/lan-playlist-daemon/config.toml`. All keys with their defaults: `app_url` and `device_token` (required), `spotify_executable_path`, `restart_on_exit` (default true), `listener_port` (default 9753), `heartbeat_interval_sec` (float, 0.5..30, default 1), `waveform_latency_compensation_ms` (0..5000, default 0), `alsa_ring_buffer_latency_factor` (0.05..1.0, default: measured once, else 0.5), `waveform_latency_mode` (`click`|`passive`|`lazy`|`hybrid`|`active`, default `active`), `waveform_auto_latency` (bool, default true), `plugins_dir`, `plugins_enabled` (default true), `allow_unsigned` (default: false when `signing_pubkey` is set, otherwise true), `signing_pubkey`. It sends a heartbeat (default every 1 s) to `POST /api/device/heartbeat` and listens for commands on the listener port (default 9753), both authenticated with the device token. On Linux the loopback waveform capture needs `pulseaudio-utils` (PulseAudio) or `pipewire-pulse` (PipeWire); on Windows it uses WASAPI loopback.

The daemon supervises the Spotify desktop client (starts and restarts it in the active graphical session, opens the playlist) and exposes OS-level controls to the backend over its listener port: `play`, `pause`, `volume` (Spotify app volume), `device_volume` (output device volume), `open_playlist`, `client_start`, `client_restart`, `list_devices`, `set_device`. Commands are authenticated with the `X-Device-Token` header. Its logs travel to the admin UI via the heartbeat, so the daemon log tab in the admin UI shows them without any extra setup.

Windows: build the onefile executable with PyInstaller (`pyinstaller daemon/daemon.spec` in `daemon/`), then run `lan-playlist-daemon.exe` with a TOML config at one of the fixed search paths above (on Windows the working-directory file `lan-playlist-daemon.toml` is the natural choice).

## Waveform sources

Song cards can show a waveform background, configured via the optional `WAVEFORM_SOURCE` variable:

- `daemon` (default): recorded by the daemon via loopback capture of the default output on the playback PC and sent to the backend inside the heartbeat. No Spotify quota needed; requires loopback access (WASAPI on Windows, `parecord`/`pactl` from `pulseaudio-utils` or `pipewire-pulse` on Linux). While the current song is playing, its waveform grows live on the card.
- `api`: fetched from the Spotify audio-analysis endpoint. Only works with a Spotify business account with extended quota; with a normal Premium account the endpoint answers 403 and waveforms stay empty.
- `off`: no waveforms at all; cards render neither wave nor placeholder.

## Security notes

The app is LAN-only by design: do not expose it to the internet, no tunnels, no reverse proxy with public host mapping. Secrets (device tokens, passwords, session values) are never written to logs or API responses; the `.env` file is gitignored and `.env.example` contains placeholders only. Login attempts are rate limited, sessions expire after a configurable lifetime and idle timeout, and admin permissions are enforced per endpoint (a missing permission yields HTTP 403).

## Backup

SQLite only: stop the container and copy the database file from the Docker volume:

```bash
docker compose stop app
cp -r /var/lib/docker/volumes/lan-playlist_lan-playlist-data/_data/app.db ./app.db.backup
docker compose start app
```

## Development

```bash
cd backend && pip install -e ".[test]" && python -m pytest   # backend tests (Spotify API mocked)
cd daemon && pip install -e ".[test]" && python -m pytest    # daemon tests (platform calls mocked)
cd frontend && npm install && npm run build                  # frontend build (vite)
```

All automated tests run in GitHub Actions on every push to `main`: backend and daemon pytest with all external services mocked (no test ever calls the real Spotify API), the frontend vite build, headless-Chromium UI checks with screenshots, and a Windows job for the daemon paths and its executable build.

## Dependencies

- Backend: Python 3.11+, FastAPI, SQLAlchemy, APScheduler, pydantic, pydantic-settings, argon2-cffi, httpx, skyfield (see `backend/pyproject.toml`)
- Daemon: Python 3.11+, numpy and librosa for the audio analysis, sounddevice on Windows, pydbus/dbus-python/PyGObject on Linux (see `daemon/pyproject.toml`)
- Frontend: Node.js with the npm dependencies from `frontend/package.json` (React, Vite, TypeScript, Tailwind, TanStack Query, recharts)
- Runtime: Docker with the compose plugin on the server host

## License

0BSD - see [LICENSE](LICENSE).
