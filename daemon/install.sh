#!/usr/bin/env bash
# Single-command daemon install/uninstall (no sudo pip).
#
#   ./daemon/install.sh            install into a user-owned venv
#   ./daemon/install.sh uninstall  remove venv, systemd unit and (optionally) the config
#
# The daemon must run as the logged-in desktop user (not root): it needs the
# user's PulseAudio/PipeWire session (pactl) and starts Spotify in the user's
# graphical session. The installer detects that user and writes it into the
# systemd unit.
#
# Remaining manual steps after install:
#   1. edit /etc/lan-playlist-daemon.env (app URL, device token, spotify path)
#   2. sudo systemctl daemon-reload && sudo systemctl enable --now lan-playlist-daemon
set -euo pipefail

DAEMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${LAN_PLAYLIST_DAEMON_VENV:-$HOME/.local/share/lan-playlist-daemon/venv}"
CONFIG_FILE="${LAN_PLAYLIST_DAEMON_ENV:-/etc/lan-playlist-daemon.env}"
UNIT_SRC="$DAEMON_DIR/lan-playlist-daemon.service"
UNIT_DST="/etc/systemd/system/lan-playlist-daemon.service"

MODE="${1:-install}"

uninstall() {
  echo "[uninstall] stopping service (if present)"
  sudo systemctl stop lan-playlist-daemon 2>/dev/null || true
  sudo systemctl disable lan-playlist-daemon 2>/dev/null || true
  if [ -f "$UNIT_DST" ]; then
    sudo rm -f "$UNIT_DST"
    sudo systemctl daemon-reload || true
    echo "[uninstall] removed $UNIT_DST"
  fi
  rm -rf "$(dirname "$VENV_DIR")"
  echo "[uninstall] removed venv $VENV_DIR"
  if [ -f "$CONFIG_FILE" ]; then
    read -rp "[uninstall] also delete $CONFIG_FILE? [y/N] " ans
    if [ "$ans" = "y" ] || [ "$ans" = "Y" ]; then
      sudo rm -f "$CONFIG_FILE"
      echo "[uninstall] removed $CONFIG_FILE"
    fi
  fi
  echo "[done] daemon uninstalled."
}

install() {
  echo "[install] creating venv at $VENV_DIR"
  python3 -m venv "$VENV_DIR"

  echo "[install] installing daemon into the venv (no sudo, incl. Linux extras like pydbus)"
  "$VENV_DIR/bin/pip" install --upgrade pip
  "$VENV_DIR/bin/pip" install "$DAEMON_DIR[linux]"

  echo "[install] console script: $VENV_DIR/bin/lan-playlist-daemon"

  # detect the logged-in desktop user so the daemon can reach the user's
  # audio session (pactl) and start Spotify in the user's graphical session
  DESKTOP_USER="${SUDO_USER:-$(logname 2>/dev/null || echo "$USER")}"
  DESKTOP_UID="$(id -u "$DESKTOP_USER")"
  echo "[install] desktop user: $DESKTOP_USER (uid $DESKTOP_UID)"

  UNIT_TMP="$(mktemp)"
  # rewrite ExecStart/User and inject the user's PulseAudio environment INTO the
  # [Service] section (appending at the end would land in [Install] -> systemd
  # warns "Unknown key 'Environment' in section [Install]" and may exit 203)
  sed -e "s|^ExecStart=.*|ExecStart=$VENV_DIR/bin/lan-playlist-daemon|" \
      -e "s|^User=.*|User=$DESKTOP_USER|" \
      -e "s|^RestartSec=.*|RestartSec=5\nEnvironment=XDG_RUNTIME_DIR=/run/user/$DESKTOP_UID\nEnvironment=PULSE_SERVER=unix:/run/user/$DESKTOP_UID/pulse/native|" \
      "$UNIT_SRC" > "$UNIT_TMP"

  if [ "$(id -u)" = "0" ] || sudo -n true 2>/dev/null; then
    sudo cp "$UNIT_TMP" "$UNIT_DST"
    echo "[install] systemd unit written to $UNIT_DST (User=$DESKTOP_USER)"
    echo "[next]    sudo systemctl daemon-reload && sudo systemctl enable --now lan-playlist-daemon"
  else
    cp "$UNIT_TMP" "$HOME/lan-playlist-daemon.service"
    echo "[install] not root: unit written to $HOME/lan-playlist-daemon.service"
    echo "[next]    sudo cp $HOME/lan-playlist-daemon.service $UNIT_DST"
    echo "[next]    sudo systemctl daemon-reload && sudo systemctl enable --now lan-playlist-daemon"
  fi
  rm -f "$UNIT_TMP"

  if [ ! -f "$CONFIG_FILE" ]; then
    echo "[next]    create $CONFIG_FILE with:"
    echo "          DAEMON_APP_URL=http://<server-lan-ip>:8000"
    echo "          DAEMON_DEVICE_TOKEN=<token from AdminUI>"
    echo "          DAEMON_SPOTIFY_EXECUTABLE_PATH=/usr/bin/spotify"
    echo "          DAEMON_RESTART_ON_EXIT=1"
    echo "          DAEMON_LISTENER_PORT=9753"
  fi

  echo "[done] daemon installed. Edit the config, then enable the service (see [next] lines)."
}

case "$MODE" in
  install) install ;;
  uninstall) uninstall ;;
  *) echo "usage: $0 [install|uninstall]" >&2; exit 2 ;;
esac
