#!/usr/bin/env bash
# Single-command daemon install/uninstall (no sudo pip).
#
#   ./daemon/install.sh              install into a venv + write config template + unit
#   ./daemon/install.sh uninstall    remove venv, systemd unit and (optionally) the config
#
# The daemon runs as the logged-in desktop user (User= in the unit), so the venv
# must be readable/executable by that user - never inside /root. The installer
# picks a suitable venv location and verifies the entry point is executable
# by the service user (otherwise systemd fails with status=203/EXEC).
set -euo pipefail

DAEMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_SRC="$DAEMON_DIR/lan-playlist-daemon.service"
# LAN_PLAYLIST_UNIT_DST override exists for tests only
UNIT_DST="${LAN_PLAYLIST_UNIT_DST:-/etc/systemd/system/lan-playlist-daemon.service}"

MODE="${1:-install}"

# --- pick the desktop user the service will run as ---
desktop_user() {
  if [ -n "${SUDO_USER:-}" ]; then echo "$SUDO_USER"; return; fi
  logname 2>/dev/null || echo "$USER"
}
DESKTOP_USER="$(desktop_user)"
DESKTOP_HOME="$(getent passwd "$DESKTOP_USER" | cut -d: -f6)"
DESKTOP_UID="$(id -u "$DESKTOP_USER")"

# --- pick a venv location accessible by the desktop user ---
pick_venv_dir() {
  if [ -n "${LAN_PLAYLIST_DAEMON_VENV:-}" ]; then echo "$LAN_PLAYLIST_DAEMON_VENV"; return; fi
  # never use /root for a service running as another user (203/EXEC permission denied)
  if [ "$(id -u)" = "0" ] && [ "$DESKTOP_HOME" != "/root" ]; then
    echo "/opt/lan-playlist-daemon/venv"
  else
    echo "$DESKTOP_HOME/.local/share/lan-playlist-daemon/venv"
  fi
}

pick_config_file() {
  if [ -n "${LAN_PLAYLIST_DAEMON_CONFIG:-}" ]; then echo "$LAN_PLAYLIST_DAEMON_CONFIG"; return; fi
  if [ "$(id -u)" = "0" ]; then echo "/etc/lan-playlist-daemon/config.toml"; else echo "$DESKTOP_HOME/.config/lan-playlist-daemon/config.toml"; fi
}

# --- MOD-361: system build dependencies so pip can build dbus-python/PyGObject ---
# per distro, installed only when missing (--needed / dpkg check)
install_dbus_build_deps() {
  if command -v pacman >/dev/null 2>&1; then
    local pkgs=(base-devel pkgconf dbus glib2 gobject-introspection cairo)
    local missing=()
    local p
    for p in "${pkgs[@]}"; do
      pacman -Q "$p" >/dev/null 2>&1 || missing+=("$p")
    done
    if [ "${#missing[@]}" -gt 0 ]; then
      echo "[install] pacman: installing missing D-Bus build deps: ${missing[*]}"
      sudo pacman -S --needed --noconfirm "${missing[@]}"
    else
      echo "[install] pacman: D-Bus build deps already present"
    fi
  elif command -v apt-get >/dev/null 2>&1; then
    local pkgs=(build-essential pkg-config libdbus-1-dev libglib2.0-dev libgirepository1.0-dev libcairo2-dev)
    local missing=()
    local p
    for p in "${pkgs[@]}"; do
      dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
    done
    if [ "${#missing[@]}" -gt 0 ]; then
      echo "[install] apt: installing missing D-Bus build deps: ${missing[*]}"
      sudo apt-get update
      sudo apt-get install -y "${missing[@]}"
    else
      echo "[install] apt: D-Bus build deps already present"
    fi
  else
    echo "[install] WARNING: unknown package manager - make sure a compiler, pkg-config and the D-Bus/GObject introspection headers are installed, otherwise pip cannot build dbus-python/PyGObject" >&2
  fi
}

# --- MOD-382/D-077: stop a running daemon BEFORE touching the venv or the unit ---
# Decision tree: 1. unit not installed (no unit file and systemctl cat fails) -> nothing
# to stop; 2. unit installed but inactive -> nothing to stop; 3. active -> stop, and
# abort (exit 1) when the stop fails, before anything is created or overwritten.
stop_running_daemon() {
  if [ ! -e "$UNIT_DST" ] && ! systemctl cat lan-playlist-daemon >/dev/null 2>&1; then
    echo "[install] no systemd unit for lan-playlist-daemon installed - nothing to stop"
    return 0
  fi
  if ! systemctl is-active --quiet lan-playlist-daemon 2>/dev/null; then
    echo "[install] unit installed but inactive - nothing to stop"
    return 0
  fi
  echo "[install] daemon is running - stopping lan-playlist-daemon before touching the venv or the unit"
  if sudo systemctl stop lan-playlist-daemon; then
    echo "[install] daemon stopped"
    return 0
  fi
  printf '\033[0;31m[install] ERROR: could not stop the running daemon (systemctl stop failed - root/sudo required); aborting before any file is created or overwritten\033[0m\n' >&2
  return 1
}

uninstall() {
  echo "[uninstall] stopping service (if present)"
  sudo systemctl stop lan-playlist-daemon 2>/dev/null || true
  sudo systemctl disable lan-playlist-daemon 2>/dev/null || true
  if [ -f "$UNIT_DST" ]; then
    sudo rm -f "$UNIT_DST"
    sudo systemctl daemon-reload || true
    echo "[uninstall] removed $UNIT_DST"
  fi
  VENV_DIR="$(pick_venv_dir)"
  rm -rf "$(dirname "$VENV_DIR")"
  echo "[uninstall] removed venv $VENV_DIR"
  CONFIG_FILE="$(pick_config_file)"
  if [ -f "$CONFIG_FILE" ]; then
    read -rp "[uninstall] also delete $CONFIG_FILE? [y/N] " ans
    if [ "$ans" = "y" ] || [ "$ans" = "Y" ]; then
      rm -f "$CONFIG_FILE" 2>/dev/null || sudo rm -f "$CONFIG_FILE"
      echo "[uninstall] removed $CONFIG_FILE"
    fi
  fi
  echo "[done] daemon uninstalled."
}

install() {
  # MOD-382: a running daemon must be stopped first - never pip-install into the venv
  # a live daemon runs from, never overwrite its unit while the service is active
  if ! stop_running_daemon; then
    exit 1
  fi
  VENV_DIR="$(pick_venv_dir)"
  CONFIG_FILE="$(pick_config_file)"
  echo "[install] desktop user: $DESKTOP_USER (uid $DESKTOP_UID), venv: $VENV_DIR, config: $CONFIG_FILE"

  echo "[install] creating venv at $VENV_DIR"
  if [ "$(id -u)" = "0" ] && [ "$DESKTOP_HOME" != "/root" ] && [ "${VENV_DIR#/opt}" != "$VENV_DIR" ]; then
    mkdir -p /opt/lan-playlist-daemon
    # MOD-240: --system-site-packages so the system bindings python-dbus/python-gobject
    # (python3-dbus/python3-gi on Debian) stay visible in the venv (no CLI fallback needed)
    python3 -m venv --system-site-packages "$VENV_DIR"
    # service user must be able to traverse and execute
    chmod 755 /opt /opt/lan-playlist-daemon
    chmod -R a+rX "$VENV_DIR"
  else
    if [ "$(id -u)" = "0" ]; then
      sudo -u "$DESKTOP_USER" python3 -m venv --system-site-packages "$VENV_DIR"
    else
      python3 -m venv --system-site-packages "$VENV_DIR"
    fi
  fi

  # MOD-361: system build deps first, then pip builds dbus-python/PyGObject into the venv
  install_dbus_build_deps

  # D-524: librosa (key/BPM analysis, ISC license) is a package dependency in
  # pyproject.toml and is installed automatically with this pip call - no extra line here
  echo "[install] installing daemon into the venv (no sudo, incl. Linux extras pydbus/dbus-python/PyGObject + librosa via pyproject)"
  if [ "$(id -u)" = "0" ] && [ "$DESKTOP_HOME" != "/root" ] && [ "${VENV_DIR#/opt}" != "$VENV_DIR" ]; then
    "$VENV_DIR/bin/pip" install "$DAEMON_DIR[linux]"
    chmod -R a+rX "$VENV_DIR"
  else
    "$VENV_DIR/bin/pip" install "$DAEMON_DIR[linux]"
  fi

  # MOD-361: smoke check - without importable bindings the daemon would silently
  # fall back to the CLI tools; fail the install with a clear message instead
  echo "[install] smoke check: import dbus + pydbus in the venv"
  if ! "$VENV_DIR/bin/python" -c "import dbus, pydbus" >/dev/null 2>&1; then
    echo "[install] ERROR: 'import dbus, pydbus' failed in $VENV_DIR - the daemon would use the CLI fallback." >&2
    echo "[install]        Install the system build deps (pacman: base-devel pkgconf dbus glib2 gobject-introspection cairo;" >&2
    echo "[install]        apt: build-essential pkg-config libdbus-1-dev libglib2.0-dev libgirepository1.0-dev libcairo2-dev) and re-run ./daemon/install.sh" >&2
    exit 1
  fi
  echo "[install] smoke check ok: dbus + pydbus importable in the venv"

  ENTRY="$VENV_DIR/bin/lan-playlist-daemon"
  echo "[install] console script: $ENTRY"

  # verify the service user can actually execute the entry point (avoids 203/EXEC)
  if ! sudo -u "$DESKTOP_USER" test -x "$ENTRY" 2>/dev/null; then
    echo "[install] WARNING: $DESKTOP_USER cannot execute $ENTRY - fixing permissions"
    chmod -R a+rX "$VENV_DIR" 2>/dev/null || sudo chmod -R a+rX "$VENV_DIR"
  fi
  if ! sudo -u "$DESKTOP_USER" test -x "$ENTRY" 2>/dev/null; then
    echo "[install] ERROR: $ENTRY still not executable by $DESKTOP_USER - check venv location (must not be under /root)" >&2
    exit 1
  fi

  # config template (TOML) if missing
  if [ ! -f "$CONFIG_FILE" ]; then
    mkdir -p "$(dirname "$CONFIG_FILE")" 2>/dev/null || sudo mkdir -p "$(dirname "$CONFIG_FILE")"
    cat > "$CONFIG_FILE.tmp" <<'TOML'
# lan-playlist daemon configuration (TOML) - the daemon reads NO environment
# variables; this file is the only configuration source. Search order:
#   ./lan-playlist-daemon.toml, /etc/lan-playlist-daemon/config.toml,
#   ~/.config/lan-playlist-daemon/config.toml (first existing file wins)
app_url = "http://192.168.1.10:8000"   # LAN address of the app server (required)
device_token = "CHANGE_ME"            # from AdminUI -> Monitoring -> Device-Tokens (required)
spotify_executable_path = "/usr/bin/spotify"
restart_on_exit = true
listener_port = 9753
# heartbeat interval in seconds, float, allowed range 0.5..30 (default 1)
heartbeat_interval_sec = 1
# waveform_latency_compensation_ms = 0        # surcharge on the estimated sink latency, 0..5000
# alsa_ring_buffer_latency_factor = 0.5       # Linux ring-buffer damping, 0.05..1.0 (default: measured, else 0.5)
# waveform_latency_mode = "active"            # click|passive|lazy|hybrid|active
# waveform_auto_latency = true                # apply the measured loopback latency automatically
# plugins_dir = "~/.config/lan-playlist-daemon/plugins"
# plugins_enabled = true
# allow_unsigned = true                       # default: false when signing_pubkey is set
# signing_pubkey = ""                         # optional ed25519 public key (hex)
TOML
    if mv "$CONFIG_FILE.tmp" "$CONFIG_FILE" 2>/dev/null; then
      echo "[install] config template written to $CONFIG_FILE - EDIT IT (app_url, device_token)"
    else
      sudo mv "$CONFIG_FILE.tmp" "$CONFIG_FILE"
      echo "[install] config template written to $CONFIG_FILE - EDIT IT (app_url, device_token)"
    fi
  else
    echo "[install] config already exists: $CONFIG_FILE"
  fi

  # systemd unit: ExecStart/User injected into [Service]; the daemon reads its TOML
  # config from the fixed search paths, so no DAEMON_CONFIG environment is set
  UNIT_TMP="$(mktemp)"
  sed -e "s|^ExecStart=.*|ExecStart=$ENTRY|" \
      -e "s|^User=.*|User=$DESKTOP_USER|" \
      -e "s|^RestartSec=.*|RestartSec=5\nEnvironment=XDG_RUNTIME_DIR=/run/user/$DESKTOP_UID\nEnvironment=PULSE_SERVER=unix:/run/user/$DESKTOP_UID/pulse/native\nEnvironment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$DESKTOP_UID/bus\nEnvironment=DISPLAY=:0\nEnvironment=WAYLAND_DISPLAY=wayland-0|" \
      "$UNIT_SRC" > "$UNIT_TMP"

  if [ "$(id -u)" = "0" ] || sudo -n true 2>/dev/null; then
    sudo cp "$UNIT_TMP" "$UNIT_DST"
    sudo systemctl daemon-reload
    echo "[install] systemd unit written to $UNIT_DST + daemon-reload done (User=$DESKTOP_USER, config: $CONFIG_FILE)"
  else
    cp "$UNIT_TMP" "$HOME/lan-playlist-daemon.service"
    echo "[install] not root: unit written to $HOME/lan-playlist-daemon.service"
    echo "[next]    sudo cp $HOME/lan-playlist-daemon.service $UNIT_DST && sudo systemctl daemon-reload"
  fi
  rm -f "$UNIT_TMP"

  # MOD-382: the installer never starts/restarts/enables the daemon - it was stopped
  # before the install (if it ran) and is deliberately left stopped
  echo "[done] daemon installed. The daemon was intentionally left stopped - edit $CONFIG_FILE, then start it manually with:"
  echo "[next]    sudo systemctl start lan-playlist-daemon   (first-time setup: sudo systemctl enable --now lan-playlist-daemon)"
}

case "$MODE" in
  install) install ;;
  uninstall) uninstall ;;
  *) echo "usage: $0 [install|uninstall]" >&2; exit 2 ;;
esac
