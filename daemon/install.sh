#!/usr/bin/env bash
# Single-command daemon install (no sudo pip): creates a user-owned venv and
# installs the daemon into it. Remaining manual steps afterwards:
#   1. edit the config file (see output)
#   2. install the systemd unit (needs sudo once) and enable it:
#        sudo cp .../lan-playlist-daemon.service /etc/systemd/system/
#        sudo systemctl daemon-reload && sudo systemctl enable --now lan-playlist-daemon
set -euo pipefail

DAEMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${LAN_PLAYLIST_DAEMON_VENV:-$HOME/.local/share/lan-playlist-daemon/venv}"
CONFIG_FILE="${LAN_PLAYLIST_DAEMON_ENV:-/etc/lan-playlist-daemon.env}"
UNIT_SRC="$DAEMON_DIR/lan-playlist-daemon.service"
UNIT_DST="/etc/systemd/system/lan-playlist-daemon.service"

echo "[install] creating venv at $VENV_DIR"
python3 -m venv "$VENV_DIR"

echo "[install] installing daemon into the venv (no sudo)"
"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install "$DAEMON_DIR"

echo "[install] console script: $VENV_DIR/bin/lan-playlist-daemon"

if [ -w /etc/systemd/system ] || [ "$(id -u)" = "0" ]; then
  sed "s|^ExecStart=.*|ExecStart=$VENV_DIR/bin/lan-playlist-daemon|" "$UNIT_SRC" > "$UNIT_DST"
  echo "[install] systemd unit written to $UNIT_DST (ExecStart=$VENV_DIR/bin/lan-playlist-daemon)"
  echo "[next]    sudo systemctl daemon-reload && sudo systemctl enable --now lan-playlist-daemon"
else
  sed "s|^ExecStart=.*|ExecStart=$VENV_DIR/bin/lan-playlist-daemon|" "$UNIT_SRC" > "$HOME/lan-playlist-daemon.service"
  echo "[install] not root: unit template written to $HOME/lan-playlist-daemon.service"
  echo "[next]    sudo cp $HOME/lan-playlist-daemon.service $UNIT_DST"
  echo "[next]    sudo systemctl daemon-reload && sudo systemctl enable --now lan-playlist-daemon"
fi

if [ ! -f "$CONFIG_FILE" ]; then
  echo "[next]    create $CONFIG_FILE with:"
  echo "          DAEMON_APP_URL=http://<server-lan-ip>:8000"
  echo "          DAEMON_DEVICE_TOKEN=<token from AdminUI>"
  echo "          DAEMON_SPOTIFY_EXECUTABLE_PATH=/usr/bin/spotify"
  echo "          DAEMON_RESTART_ON_EXIT=1"
  echo "          DAEMON_LISTENER_PORT=9753"
fi

echo "[done] daemon installed. Edit the config, then enable the service (see [next] lines)."
