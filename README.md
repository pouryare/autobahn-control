# autobahn-control

A small GTK control panel for the [autobahn](https://getsomefreedom.org/utils/autobahn) AI-subscription rotator proxy. It lives in your start menu and lets you start, stop, and restart the proxy, watch live per-key health, edit subscriptions, manage load-balancing tiers, and update the binary — all without leaving the dashboard. The control panel never runs the proxy itself; it drives a separate `systemd --user` service, so the proxy keeps running after you close the window.

## Features

- **Start / Stop / Restart** the `autobahn.service` systemd user unit.
- **Live status** dot + label (green = running, red = stopped).
- **Live key health** — one row per configured subscription with a green (healthy) / yellow (cooling) / red (dead) dot, polled from `GET /admin/status`.
- **Failover priority reorder** — ↑/↓ buttons per key, persisted via `POST /admin/reorder`.
- **Inline subscription editor** — add / edit / remove subscriptions with advanced failover fields (`max_retries`, `reset_window`, `backoff`, `default_effort`, `proxy`) and behavior flags (`loop_guard`, `strip_thinking`, `strip_reasoning_history`, `degenerate_guard`, `sanitize_tool_calls`). Safe YAML writes: backup + validate + atomic replace, preserving the rest of `config.yaml`.
- **Tiers & load balancing** — toggle `balanced: true` per tier (least-busy distribution).
- **Server settings** — edit `bind`, `auth_token`, TLS, and the raw debug capture toggle.
- **Usage summary** — read-only view of `GET /admin/usage`.
- **Update checker + updater** — `git pull` + `make` + `sudo make install`, then restart.

## Requirements

- **Python 3** (3.8+; developed against 3.14).
- **PyGObject** (`python3-gi`) with **GTK 3** (`libgtk-3-0`).
- **systemd** (user session) to run `autobahn.service`.
- A **Wayland or X11** graphical session.
- The `autobahn` binary installed at `/usr/local/bin/autobahn` (built from the main repo) and a config at `~/.config/autobahn/config.yaml`.
- `git`, `make`, and `sudo` (only for the built-in updater).

## Installation

### 1. Get the repository

```sh
git clone <your-remote-url> /home/pourya/Projects/autobahn-control
# or, if you already copied it:
cd /home/pourya/Projects/autobahn-control
```

### 2. Install system dependencies

**Debian / Ubuntu**

```sh
sudo apt update
sudo apt install -y python3 python3-gi gir1.2-gtk-3.0 systemd
```

**Fedora**

```sh
sudo dnf install -y python3 python3-gobject gtk3 systemd
```

**Arch Linux**

```sh
sudo pacman -S --needed python python-gobject gtk3 systemd
```

### 3. Run the app directly

```sh
python3 /home/pourya/Projects/autobahn-control/autobahn_control.py
```

### 4. Create / use the systemd user unit

A ready-to-use unit ships as [`autobahn.service`](autobahn.service). Copy it into your systemd user directory:

```sh
mkdir -p ~/.config/systemd/user
cp /home/pourya/Projects/autobahn-control/autobahn.service ~/.config/systemd/user/autobahn.service
systemctl --user daemon-reload
```

The unit runs `/usr/local/bin/autobahn serve` and reads subscription keys from `~/.config/autobahn/env` (optional) referenced as `${GLM_KEY}` etc. in `config.yaml`.

### 5. Enable and start the service

```sh
systemctl --user enable --now autobahn.service
```

### 6. Check status and logs

```sh
systemctl --user status autobahn.service
journalctl --user -u autobahn.service -f
```

### 7. (Optional) Start-menu launcher

```sh
mkdir -p ~/.local/share/applications
sed "s|%h|$HOME|g" /home/pourya/Projects/autobahn-control/autobahn-control.desktop \
  > ~/.local/share/applications/autobahn-control.desktop
update-desktop-database ~/.local/share/applications 2>/dev/null || true
```

Then launch **autobahn control** from your start menu.

## Updating

```sh
cd /home/pourya/Projects/autobahn-control
git pull
```

You can also use the in-app **Check for updates** → **Update & rebuild** buttons, which pull, rebuild, and reinstall the `autobahn` binary, then restart the service.

## Uninstalling

```sh
systemctl --user stop autobahn.service
systemctl --user disable autobahn.service
rm -f ~/.config/systemd/user/autobahn.service
systemctl --user daemon-reload
rm -rf /home/pourya/Projects/autobahn-control
# optional: remove the start-menu entry
rm -f ~/.local/share/applications/autobahn-control.desktop
```

## Troubleshooting

**Missing GTK / PyGObject dependencies**
If you see `ModuleNotFoundError: No module named 'gi'` or GTK errors, install the packages from step 2 for your distro. Verify with:

```sh
python3 -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk; print('GTK OK')"
```

**Wayland / X11 display variables**
The app needs a display. In a normal graphical session these are set automatically. If launching from a bare TTY or over SSH, set them explicitly, e.g.:

```sh
export DISPLAY=:0
export WAYLAND_DISPLAY=wayland-0
export XDG_RUNTIME_DIR=/run/user/$(id -u)
python3 /home/pourya/Projects/autobahn-control/autobahn_control.py
```

**systemd user lingering**
To keep the proxy (and the user service) running after you log out, enable lingering:

```sh
sudo loginctl enable-linger "$USER"
```

**Empty health list**
The health panel shows keys returned by `/admin/status`, which requires the proxy to be running. Start it with `systemctl --user start autobahn.service` (or the Start button). Your subscriptions are read from `~/.config/autobahn/config.yaml` and are never modified by simply viewing the panel.

**GTK schema warning (`antialiasing`)**
On some GNOME versions GTK 3 aborts on a settings-schema mismatch. This repo ships a corrected schema in [`schemas/`](schemas) that the app prepends automatically — no action needed.

## Project structure

```
autobahn-control/
├── autobahn_control.py        # the GTK application (controller + panels)
├── autobahn.service           # systemd --user unit for the autobahn proxy
├── autobahn-control.desktop   # start-menu launcher template
├── install.sh                 # builds the binary, installs service + launcher
├── schemas/                   # local gsettings schema fix for GTK 3
├── .gitignore
├── LICENSE                    # AGPL-3.0
└── README.md
```

## License

This project is licensed under the **GNU Affero General Public License, version 3.0** (AGPL-3.0). See [`LICENSE`](LICENSE) for the full text.

## Contributing

1. Fork the repository and create a feature branch.
2. Make your changes, keeping the app dependency-free (standard library + GTK 3 only).
3. Verify it compiles and launches:

   ```sh
   python3 -m py_compile autobahn_control.py
   ```

4. Open a pull request describing the change and how you tested it.

By contributing, you agree that your contributions are licensed under the AGPL-3.0.