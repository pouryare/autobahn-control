#!/usr/bin/env bash
#
# install.sh — build & install autobahn + the control app.
#
# Steps:
#   1. Build the autobahn binary from the repo and install to /usr/local/bin (sudo).
#   2. Install the systemd --user service (autobahn.service).
#   3. Install the control app's .desktop launcher into the start menu.
#   4. Reload systemd and (optionally) start the service now.
#
# Run from anywhere:  ./install.sh
#
set -euo pipefail

CONTROL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${AUTOBRAHN_REPO:-$HOME/Projects/autobahn}"
SERVICE="autobahn.service"
UNIT_DIR="$HOME/.config/systemd/user"
APP_DIR="$HOME/.local/share/applications"

echo "==> control dir : $CONTROL_DIR"
echo "==> repo dir    : $REPO_DIR"
echo

# 1. Build + install the main binary -----------------------------------------
if [ -d "$REPO_DIR/.git" ] || [ -f "$REPO_DIR/Makefile" ]; then
  echo "==> building autobahn from $REPO_DIR"
  make -C "$REPO_DIR" build
  echo "==> installing binary to /usr/local/bin (sudo)"
  sudo make -C "$REPO_DIR" install
else
  echo "!! repo not found at $REPO_DIR — skipping binary build/install"
fi
echo

# 2. systemd --user service --------------------------------------------------
echo "==> installing systemd user service"
mkdir -p "$UNIT_DIR"
cp "$CONTROL_DIR/$SERVICE" "$UNIT_DIR/$SERVICE"
systemctl --user daemon-reload
echo

# 3. start-menu launcher -----------------------------------------------------
echo "==> installing start-menu launcher"
mkdir -p "$APP_DIR"
# Expand %h in the Exec line to the real home at install time.
sed "s|%h|$HOME|g" "$CONTROL_DIR/autobahn-control.desktop" > "$APP_DIR/autobahn-control.desktop"
chmod +x "$APP_DIR/autobahn-control.desktop"
update-desktop-database "$APP_DIR" 2>/dev/null || true
echo

# 4. done --------------------------------------------------------------------
echo "==> install complete"
echo
echo "Start/stop the proxy now with:"
echo "    systemctl --user start $SERVICE"
echo "or open 'autobahn control' from your start menu."
echo
echo "To start automatically at login:"
echo "    systemctl --user enable $SERVICE"