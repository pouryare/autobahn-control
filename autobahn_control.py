#!/usr/bin/env python3
"""
autobahn-control — a tiny GTK3 front-end for the autobahn proxy.

It does NOT run the proxy itself. It starts/stops/restarts a separate
systemd --user service (autobahn.service), so the proxy keeps running
even after you close this window.

Features:
  * live status dot + label (green/red), refreshed every 5s;
  * live key-health panel — one button per configured subscription with a
    green (healthy) / yellow (cooling) / red (dead) dot, polled from the
    proxy's GET /admin/status endpoint (bind read from config.yaml);
  * inline subscription editor — add / edit / remove subscriptions, with
    advanced failover fields and behavior flags, using safe YAML writes
    (backup + validate + atomic replace) that preserve the rest of the file;
  * failover priority reorder (↑/↓) via POST /admin/reorder;
  * Tiers & load-balancing panel (balanced: true per tier);
  * Server settings (bind / auth_token / TLS) + raw debug capture toggle;
  * read-only usage summary (GET /admin/usage);
  * update checker + updater (git pull + make + sudo make install).

Everything is configurable via environment variables (see install.sh).
"""

import os
import sys
import json
import time
import shutil
import tempfile
import subprocess
import threading
import urllib.request

# Work around a GTK3 / gnome-settings-daemon version skew on this host where
# the "antialiasing" key lives only in the .deprecated schema. Prepend our
# self-contained corrected schema dir (shipped alongside this script) so GTK
# can start. No system files are modified.
_LOCAL_SCHEMAS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas")
if os.path.isdir(_LOCAL_SCHEMAS):
    _existing = os.environ.get("GSETTINGS_SCHEMA_DIR", "")
    os.environ["GSETTINGS_SCHEMA_DIR"] = (
        _LOCAL_SCHEMAS + (os.pathsep + _existing if _existing else "")
    )

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango

try:
    import yaml  # PyYAML is present on this host; used for parse + validate.
except Exception:  # noqa: BLE001
    yaml = None

# --------------------------------------------------------------------------
# Configuration (override with environment variables at launch)
# --------------------------------------------------------------------------
SERVICE = os.environ.get("AUTOBRAHN_SERVICE", "autobahn.service")
REPO_DIR = os.environ.get("AUTOBRAHN_REPO", os.path.expanduser("~/Projects/autobahn"))
CONTROL_DIR = os.environ.get(
    "AUTOBRAHN_CONTROL_DIR", os.path.expanduser("~/Projects/autobahn-control")
)
UPDATE_REMOTE = os.environ.get("AUTOBRAHN_UPDATE_REMOTE", "origin")
UPDATE_BRANCH = os.environ.get("AUTOBRAHN_UPDATE_BRANCH", "master")
CONFIG_PATH = os.environ.get(
    "AUTOBRAHN_CONFIG", os.path.expanduser("~/.config/autobahn/config.yaml")
)


def _load_version():
    """Read VERSION next to this script; fall back to 'dev'."""
    try:
        with open(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION"),
            encoding="utf-8",
        ) as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"


VERSION = _load_version()

SYSTEMCTL = "/usr/bin/systemctl"
GIT = "/usr/bin/git"

STATE_COLORS = {
    "healthy": "#33cc4d",  # green
    "cooling": "#e0b400",  # yellow
    "dead": "#cc3333",     # red
}
STATE_ORDER = {"dead": 0, "cooling": 1, "healthy": 2, "unknown": 3}

# Behavior-flag checkboxes exposed in the subscription editor.
BEHAVIOR_FLAGS = [
    "loop_guard",
    "strip_thinking",
    "strip_reasoning_history",
    "degenerate_guard",
    "sanitize_tool_calls",
]


# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------
def run(cmd, timeout=120):
    """Run a command, return (returncode, stdout+stderr). Never raises."""
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
        return p.returncode, p.stdout.strip()
    except FileNotFoundError as e:
        return 127, str(e)
    except subprocess.TimeoutExpired:
        return 124, "command timed out"


def systemctl(action):
    return run([SYSTEMCTL, "--user", action, SERVICE], timeout=30)


def service_state():
    """Return (is_active, human_text)."""
    rc, out = run([SYSTEMCTL, "--user", "is-active", SERVICE], timeout=15)
    state = out.splitlines()[-1].strip() if out else "unknown"
    return rc == 0, state


# --------------------------------------------------------------------------
# Config read
# --------------------------------------------------------------------------
def read_config_text():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return f.read()


def load_config():
    """Return (config_dict, error)."""
    if not yaml:
        return None, "PyYAML not available"
    try:
        data = yaml.safe_load(read_config_text())
    except Exception as e:  # noqa: BLE001
        return None, str(e)
    if not isinstance(data, dict):
        return None, "config is not a mapping"
    return data, None


def read_bind():
    """Read server.bind from config. Returns host:port (default 127.0.0.1:8787)."""
    default = "127.0.0.1:8787"
    try:
        lines = read_config_text().splitlines()
    except OSError:
        return default
    in_server = False
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            in_server = stripped.startswith("server:")
            continue
        if in_server and stripped.startswith("bind:"):
            val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            val = val.split("#", 1)[0].strip()
            if val:
                return val
    return default


def read_auth_token():
    """Read server.auth_token (used for master-gated admin endpoints)."""
    cfg, err = load_config()
    if err or not isinstance(cfg.get("server"), dict):
        return ""
    return str(cfg["server"].get("auth_token", "") or "")


def read_tier_configs():
    """
    Return list of {name, balanced}. Accepts both the legacy string-list
    form and the struct form. Defaults to flagship/fast unbalanced.
    """
    cfg, err = load_config()
    if err or "tiers" not in cfg:
        return [{"name": "flagship", "balanced": False}, {"name": "fast", "balanced": False}]
    tiers = cfg.get("tiers") or []
    out = []
    for t in tiers:
        if isinstance(t, dict):
            out.append({"name": str(t.get("name", "")), "balanced": bool(t.get("balanced", False))})
        else:
            out.append({"name": str(t), "balanced": False})
    return out


def read_tiers():
    """Return just the tier names (list[str])."""
    return [t["name"] for t in read_tier_configs()]


def load_subscriptions():
    """Return (subs, error). subs is the list of subscription dicts."""
    cfg, err = load_config()
    if err:
        return [], err
    subs = cfg.get("subscriptions") or []
    if not isinstance(subs, list):
        return [], "subscriptions is not a list"
    return subs, None


# The one global model list, applied identically to every subscription.
# Used as the panel default when no subscription declares models yet.
DEFAULT_MODELS = [
    {"virtual": "meta/muse-ember-1.1:free", "real": "meta/muse-ember-1.1:free"},
    {
        "virtual": "nvidia/nemotron-3-ultra-550b-a55b:free",
        "real": "nvidia/nemotron-3-ultra-550b-a55b:free",
    },
]


def read_global_models():
    """
    Return the global model list: a copy of the first subscription's
    `models` (extra ModelMap keys like context_length preserved), or
    DEFAULT_MODELS when no subscription declares any.
    """
    subs, err = load_subscriptions()
    if err:
        return [dict(m) for m in DEFAULT_MODELS]
    for s in subs:
        models = s.get("models") or []
        out = [dict(m) for m in models if isinstance(m, dict) and m.get("virtual")]
        if out:
            return out
    return [dict(m) for m in DEFAULT_MODELS]


# --------------------------------------------------------------------------
# Config write (surgical top-level block replace, safe)
# --------------------------------------------------------------------------
def _top_level_span(lines, key):
    """
    Return (start, end) line indices for a top-level `key:` block.
    start = index of the 'key:' line; end = first following line that is a
    new top-level key (column 0, not a '- ' list item) or len(lines).
    Returns (None, None) if the key is absent.
    """
    start = None
    for i, line in enumerate(lines):
        if line.startswith(key + ":") and (len(line) - len(line.lstrip())) == 0:
            start = i
            break
    if start is None:
        return None, None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j]
        if not s.strip() or s.lstrip().startswith("#"):
            continue
        indent = len(s) - len(s.lstrip())
        # Column-0 "- " lines are block-sequence items of the current key's
        # value (safe_dump renders list items at column 0), not a new key.
        if indent == 0 and not s.startswith("-"):
            end = j
            break
    return start, end


def _subscriptions_span(lines):
    return _top_level_span(lines, "subscriptions")


def _render_block(key, value):
    """Render `key:` + a block-style YAML value. Returns text ending in \n."""
    if yaml is None:
        raise RuntimeError("PyYAML not available")
    return yaml.safe_dump(
        {key: value},
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=1000,
    )


def safe_write_config(new_text):
    """
    Validate new_text, back up the current config, then atomically replace it.
    Raises on validation failure (nothing written) or write error.
    """
    if yaml is not None:
        try:
            data = yaml.safe_load(new_text)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"invalid YAML: {e}")
        if not isinstance(data, dict) or "subscriptions" not in data:
            raise RuntimeError("result is missing a subscriptions list")

    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = f"{CONFIG_PATH}.bak.{ts}"
    try:
        shutil.copy2(CONFIG_PATH, backup)
    except OSError:
        backup = f"{CONFIG_PATH}.bak"

    d = os.path.dirname(CONFIG_PATH) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.replace(tmp, CONFIG_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        try:
            shutil.copy2(backup, CONFIG_PATH)
        except OSError:
            pass
        raise


def replace_top_level(key, value):
    """Replace (or append) a top-level config block with a rendered value."""
    block = _render_block(key, value)
    lines = read_config_text().splitlines(keepends=True)
    start, end = _top_level_span(lines, key)
    if start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        new_text = "".join(lines) + block
    else:
        new_text = "".join(lines[:start]) + block + "".join(lines[end:])
    safe_write_config(new_text)


def render_subscriptions_block(subs):
    return _render_block("subscriptions", subs)


def upsert_subscription(name, sub, original_name=None):
    """Insert or replace a subscription in config.yaml."""
    subs, err = load_subscriptions()
    if err:
        raise RuntimeError(err)
    new_subs = [s for s in subs if s.get("name") != (original_name or name)]
    new_subs.append(sub)
    lines = read_config_text().splitlines(keepends=True)
    start, end = _subscriptions_span(lines)
    block = render_subscriptions_block(new_subs)
    if start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        new_text = "".join(lines) + block
    else:
        new_text = "".join(lines[:start]) + block + "".join(lines[end:])
    safe_write_config(new_text)


def remove_subscription(name):
    """Remove a subscription by name from config.yaml."""
    subs, err = load_subscriptions()
    if err:
        raise RuntimeError(err)
    new_subs = [s for s in subs if s.get("name") != name]
    lines = read_config_text().splitlines(keepends=True)
    start, end = _subscriptions_span(lines)
    if start is None:
        raise RuntimeError("no subscriptions block")
    block = render_subscriptions_block(new_subs)
    new_text = "".join(lines[:start]) + block + "".join(lines[end:])
    safe_write_config(new_text)


def write_global_models(models):
    """
    Apply one model list to every subscription: set `models:` on each,
    drop the `model:` shorthand, and rewrite the subscriptions block.
    Raises RuntimeError on validation failure (nothing written).
    """
    if not models:
        raise RuntimeError("at least one model is required")
    seen = set()
    clean = []
    for m in models:
        virt = str(m.get("virtual", "")).strip()
        real = str(m.get("real", "")).strip()
        if not virt or not real:
            raise RuntimeError("every model needs both virtual and real")
        if virt in seen:
            raise RuntimeError(f"duplicate virtual model: {virt}")
        seen.add(virt)
        entry = {"virtual": virt, "real": real}
        for k, v in m.items():
            if k not in entry:
                entry[k] = v
        clean.append(entry)

    subs, err = load_subscriptions()
    if err:
        raise RuntimeError(err)
    if not subs:
        raise RuntimeError("no subscriptions to apply models to")
    new_subs = []
    for s in subs:
        ns = dict(s)
        ns.pop("model", None)
        ns["models"] = [dict(m) for m in clean]
        new_subs.append(ns)

    lines = read_config_text().splitlines(keepends=True)
    start, end = _subscriptions_span(lines)
    if start is None:
        raise RuntimeError("no subscriptions block")
    block = render_subscriptions_block(new_subs)
    new_text = "".join(lines[:start]) + block + "".join(lines[end:])
    safe_write_config(new_text)


def write_tiers(tier_configs):
    """
    Persist tiers. Renders the struct form when any tier is balanced,
    otherwise the legacy string-list form.
    """
    if any(t.get("balanced") for t in tier_configs):
        value = [{"name": t["name"], "balanced": True} if t.get("balanced") else {"name": t["name"]} for t in tier_configs]
    else:
        value = [t["name"] for t in tier_configs]
    replace_top_level("tiers", value)


def write_server(server_dict):
    """Persist the server block (bind / auth_token / tls / raw_capture)."""
    replace_top_level("server", server_dict)


# --------------------------------------------------------------------------
# /admin endpoints
# --------------------------------------------------------------------------
def _http(method, bind, path, token=None, body=None, timeout=4):
    """Return (status, text, error)."""
    url = f"http://{bind}{path}"
    data = body.encode("utf-8") if isinstance(body, str) else body
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), None
    except Exception as e:  # noqa: BLE001
        return 0, "", str(e)


def fetch_status(bind, timeout=4):
    """GET /admin/status. Returns (rows, error)."""
    status, text, err = _http("GET", bind, "/admin/status", timeout=timeout)
    if err:
        return None, err
    try:
        return json.loads(text).get("subscriptions", []), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def admin_control(bind, name, action, timeout=4):
    """POST /admin/subscription/{name}/{action}. Returns (ok, error)."""
    status, _text, err = _http("POST", bind, f"/admin/subscription/{name}/{action}", timeout=timeout)
    return (err is None and status in (200, 204)), err


def admin_reorder(bind, order, timeout=4):
    """POST /admin/reorder with {order:[...]}. Returns (ok, error)."""
    body = json.dumps({"order": order})
    status, text, err = _http("POST", bind, "/admin/reorder", body=body, timeout=timeout)
    if err:
        return False, err
    if status in (200, 204):
        return True, None
    return False, f"HTTP {status}: {text.strip()}"


def fetch_raw_capture(bind, token, timeout=4):
    """GET /admin/raw-capture (master-gated). Returns (enabled, error)."""
    status, text, err = _http("GET", bind, "/admin/raw-capture", token=token, timeout=timeout)
    if err:
        return None, err
    try:
        return bool(json.loads(text).get("enabled", False)), None
    except Exception:  # noqa: BLE001
        return None, f"HTTP {status}: {text.strip()}"


def set_raw_capture(bind, token, enabled, timeout=4):
    """POST /admin/raw-capture {enabled:bool}. Returns (ok, error)."""
    body = json.dumps({"enabled": bool(enabled)})
    status, text, err = _http("POST", bind, "/admin/raw-capture", token=token, body=body, timeout=timeout)
    if err:
        return False, err
    if status in (200, 204):
        return True, None
    return False, f"HTTP {status}: {text.strip()}"


def fetch_usage(bind, token, timeout=5):
    """GET /admin/usage (master-gated). Returns (text, error)."""
    status, text, err = _http("GET", bind, "/admin/usage", token=token, timeout=timeout)
    if err:
        return None, err
    try:
        return json.dumps(json.loads(text), indent=2), None
    except Exception:  # noqa: BLE001
        return text, None


# --------------------------------------------------------------------------
# Update logic
# --------------------------------------------------------------------------
def check_update():
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return False, f"no git repo at {REPO_DIR}"
    rc, out = run([GIT, "-C", REPO_DIR, "fetch", UPDATE_REMOTE, UPDATE_BRANCH], timeout=60)
    if rc != 0:
        return False, f"git fetch failed:\n{out}"
    rc, local = run([GIT, "-C", REPO_DIR, "rev-parse", "HEAD"], timeout=15)
    rc2, remote = run(
        [GIT, "-C", REPO_DIR, "rev-parse", f"{UPDATE_REMOTE}/{UPDATE_BRANCH}"], timeout=15
    )
    if rc != 0 or rc2 != 0:
        return False, "could not resolve local/remote revisions"
    if local == remote:
        return False, "up to date"
    return True, f"update available ({local[:7]} → {remote[:7]})"


def apply_update(log):
    log(f"Pulling {UPDATE_REMOTE}/{UPDATE_BRANCH} in {REPO_DIR} …")
    rc, out = run([GIT, "-C", REPO_DIR, "pull", "--ff-only", UPDATE_REMOTE, UPDATE_BRANCH], timeout=120)
    log(out)
    if rc != 0:
        raise RuntimeError("git pull failed")
    log("Building autobahn …")
    rc, out = run(["make", "-C", REPO_DIR, "build"], timeout=300)
    log(out)
    if rc != 0:
        raise RuntimeError("build failed")
    log("Installing to /usr/local/bin (sudo) …")
    rc, out = run(["sudo", "make", "-C", REPO_DIR, "install"], timeout=120)
    log(out)
    if rc != 0:
        raise RuntimeError("install failed (sudo)")
    log("Restarting service …")
    rc, out = systemctl("restart")
    log(out)
    if rc != 0:
        raise RuntimeError("service restart failed")


# --------------------------------------------------------------------------
# Subscription editor (inline revealer)
# --------------------------------------------------------------------------
class SubscriptionEditor(Gtk.Revealer):
    """Inline add/edit form for one subscription. Emits via callbacks."""

    def __init__(self, on_save, on_cancel, on_remove, on_control):
        super().__init__()
        self.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.set_transition_duration(180)
        self._on_save = on_save
        self._on_cancel = on_cancel
        self._on_remove = on_remove
        self._on_control = on_control
        self._original_name = None
        self._tiers = []

        frame = Gtk.Frame()
        self.add(frame)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        inner.set_border_width(10)
        frame.add(inner)

        self.title = Gtk.Label()
        self.title.set_xalign(0)
        self.title.get_style_context().add_class("heading")
        inner.pack_start(self.title, False, False, 0)

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        inner.pack_start(grid, False, False, 0)

        def row(label, widget, r):
            l = Gtk.Label(label=label)
            l.set_xalign(1)
            grid.attach(l, 0, r, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, r, 1, 1)
            return widget

        self.name = Gtk.Entry()
        self.name.set_placeholder_text("e.g. openrouter-key-21")
        row("Name", self.name, 0)

        self.provider = Gtk.Entry()
        self.provider.set_placeholder_text("e.g. openrouter")
        row("Provider", self.provider, 1)

        self.tier = Gtk.ComboBoxText()
        row("Tier", self.tier, 2)

        self.vision = Gtk.CheckButton(label="Vision-capable")
        grid.attach(self.vision, 1, 3, 1, 1)

        self.base_url = Gtk.Entry()
        self.base_url.set_placeholder_text("https://…/v1")
        row("Base URL", self.base_url, 4)

        self.key = Gtk.Entry()
        self.key.set_placeholder_text("sk-… or ${ENV_VAR}")
        self.key.set_visibility(False)
        row("Key", self.key, 5)

        # Models are global now (Models tab) — _collect() stamps
        # read_global_models() onto every subscription it saves.

        # ---- Advanced failover + behavior (expandable) ----
        self.adv = Gtk.Expander(label="Advanced (failover & behavior)")
        adv_grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        adv_grid.set_border_width(6)
        self.adv.add(adv_grid)
        inner.pack_start(self.adv, False, False, 0)

        def arow(label, widget, r):
            l = Gtk.Label(label=label)
            l.set_xalign(1)
            adv_grid.attach(l, 0, r, 1, 1)
            widget.set_hexpand(True)
            adv_grid.attach(widget, 1, r, 1, 1)

        self.max_retries = Gtk.Entry()
        self.max_retries.set_placeholder_text("e.g. 6")
        arow("Max retries", self.max_retries, 0)

        self.reset_window = Gtk.Entry()
        self.reset_window.set_placeholder_text("e.g. 5h")
        arow("Reset window", self.reset_window, 1)

        self.backoff = Gtk.Entry()
        self.backoff.set_placeholder_text("0.5s, 1s, 2s, 4s")
        arow("Backoff", self.backoff, 2)

        self.default_effort = Gtk.Entry()
        self.default_effort.set_placeholder_text("e.g. high")
        arow("Default effort", self.default_effort, 3)

        self.proxy = Gtk.Entry()
        self.proxy.set_placeholder_text("http://host:port")
        arow("Proxy", self.proxy, 4)

        # Behavior-flag checkboxes.
        flags_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        flags_box.set_border_width(4)
        self.flag_checks = {}
        for flag in BEHAVIOR_FLAGS:
            cb = Gtk.CheckButton(label=flag)
            self.flag_checks[flag] = cb
            flags_box.pack_start(cb, False, False, 0)
        fl = Gtk.Label(label="Behavior")
        fl.set_xalign(1)
        adv_grid.attach(fl, 0, 5, 1, 1)
        adv_grid.attach(flags_box, 1, 5, 1, 1)

        # Quick control + actions.
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        inner.pack_start(actions, False, False, 0)

        self.btn_enable = Gtk.Button(label="Enable")
        self.btn_disable = Gtk.Button(label="Disable")
        self.btn_cool = Gtk.Button(label="Cool")
        self.btn_enable.connect("clicked", self._click_control, "enable")
        self.btn_disable.connect("clicked", self._click_control, "disable")
        self.btn_cool.connect("clicked", self._click_control, "cool")
        actions.pack_start(self.btn_enable, False, False, 0)
        actions.pack_start(self.btn_disable, False, False, 0)
        actions.pack_start(self.btn_cool, False, False, 0)

        spacer = Gtk.Label()
        spacer.set_hexpand(True)
        actions.pack_start(spacer, True, True, 0)

        self.btn_remove = Gtk.Button(label="Remove")
        self.btn_remove.connect("clicked", self._click_remove)
        actions.pack_start(self.btn_remove, False, False, 0)
        self.btn_cancel = Gtk.Button(label="Cancel")
        self.btn_cancel.connect("clicked", self._click_cancel)
        actions.pack_start(self.btn_cancel, False, False, 0)
        self.btn_save = Gtk.Button(label="Save")
        self.btn_save.get_style_context().add_class("suggested-action")
        self.btn_save.connect("clicked", self._click_save)
        actions.pack_start(self.btn_save, False, False, 0)

        self.banner = Gtk.Label()
        self.banner.set_xalign(0)
        self.banner.set_line_wrap(True)
        self.banner.set_visible(False)
        inner.pack_start(self.banner, False, False, 0)

    # ---- lifecycle ----
    def open_new(self):
        self._original_name = None
        self.title.set_text("Add subscription")
        self._set_tiers(self._tiers)
        for w in (self.name, self.provider, self.base_url, self.key,
                  self.max_retries, self.reset_window, self.backoff, self.default_effort, self.proxy):
            w.set_text("")
        self.vision.set_active(False)
        for cb in self.flag_checks.values():
            cb.set_active(False)
        self.adv.set_expanded(False)
        self.btn_remove.set_visible(False)
        self._set_controls_sensitive(False)
        self._banner("")
        self.set_reveal_child(True)
        self.name.grab_focus()

    def open_edit(self, name, sub):
        self._original_name = name
        self.title.set_text(f"Edit {name}")
        self._set_tiers(self._tiers)
        self.name.set_text(sub.get("name", name))
        self.provider.set_text(sub.get("provider", ""))
        self._select_tier(sub.get("tier", ""))
        self.vision.set_active(bool(sub.get("vision", False)))
        surface = sub.get("openai") or sub.get("anthropic") or {}
        self.base_url.set_text(surface.get("base_url", ""))
        self.key.set_text(surface.get("key", ""))
        # Advanced.
        self.max_retries.set_text("" if sub.get("max_retries") is None else str(sub.get("max_retries")))
        self.reset_window.set_text(str(sub.get("reset_window", "") or ""))
        backoff = sub.get("backoff") or []
        self.backoff.set_text(", ".join(str(b) for b in backoff))
        self.default_effort.set_text(str(sub.get("default_effort", "") or ""))
        self.proxy.set_text(str(sub.get("proxy", "") or ""))
        for flag, cb in self.flag_checks.items():
            cb.set_active(bool(sub.get(flag, False)))
        self.adv.set_expanded(False)
        self.btn_remove.set_visible(True)
        self._set_controls_sensitive(True)
        self._banner("")
        self.set_reveal_child(True)
        self.name.grab_focus()

    def set_tiers(self, tiers):
        self._tiers = tiers
        if self.get_reveal_child():
            self._set_tiers(tiers)

    def _set_tiers(self, tiers):
        cur = self.tier.get_active_text()
        self.tier.remove_all()
        for t in tiers:
            self.tier.append_text(t)
        if cur:
            self._select_tier(cur)

    def _select_tier(self, tier):
        for i in range(len(self._tiers)):
            if self._tiers[i] == tier:
                self.tier.set_active(i)
                return
        if not self._tiers:
            self.tier.get_model().append(0, tier)
            self.tier.set_active(0)

    def _set_controls_sensitive(self, on):
        for b in (self.btn_enable, self.btn_disable, self.btn_cool):
            b.set_sensitive(on)

    def _banner(self, msg):
        if msg:
            self.banner.set_text(msg)
            self.banner.set_visible(True)
        else:
            self.banner.set_visible(False)

    def close(self):
        self.set_reveal_child(False)

    # ---- actions ----
    def _click_cancel(self, _):
        self.close()
        self._on_cancel()

    def _click_remove(self, _):
        if self._original_name:
            self._on_remove(self._original_name)

    def _click_control(self, _b, action):
        if self._original_name:
            self._on_control(self._original_name, action)

    def _click_save(self, _):
        sub, err = self._collect()
        if err:
            self._banner(err)
            return
        self._banner("")
        self._on_save(sub, self._original_name)

    def _collect(self):
        name = self.name.get_text().strip()
        provider = self.provider.get_text().strip()
        tier = self.tier.get_active_text() or ""
        base_url = self.base_url.get_text().strip()
        key = self.key.get_text().strip()
        if not name:
            return None, "Name is required."
        if not provider:
            return None, "Provider is required."
        if not base_url:
            return None, "Base URL is required."
        if not key:
            return None, "Key is required (or ${ENV_VAR})."
        # One global list for all subscriptions (Models tab).
        models = read_global_models()

        sub = {
            "name": name,
            "provider": provider,
            "tier": tier,
            "openai": {"base_url": base_url, "key": key},
            "models": models,
        }
        if self.vision.get_active():
            sub["vision"] = True

        # Advanced failover.
        mr = self.max_retries.get_text().strip()
        if mr:
            try:
                sub["max_retries"] = int(mr)
            except ValueError:
                return None, "Max retries must be an integer."
        rw = self.reset_window.get_text().strip()
        if rw:
            sub["reset_window"] = rw
        bo = self.backoff.get_text().strip()
        if bo:
            parts = [p.strip() for p in bo.split(",") if p.strip()]
            sub["backoff"] = parts
        de = self.default_effort.get_text().strip()
        if de:
            sub["default_effort"] = de
        px = self.proxy.get_text().strip()
        if px:
            sub["proxy"] = px
        for flag, cb in self.flag_checks.items():
            if cb.get_active():
                sub[flag] = True
        return sub, None


# --------------------------------------------------------------------------
# Tiers & balancing panel
# --------------------------------------------------------------------------
class TiersPanel(Gtk.Box):
    """Edit tiers and their balanced flag. Calls on_save(list_of_tier_dicts)."""

    def __init__(self, on_save, log):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._on_save = on_save
        self._log = log
        self.rows = []  # list of (name_entry, balanced_check, row_box)

        header = Gtk.Label(label="Tiers & load balancing")
        header.set_xalign(0)
        header.get_style_context().add_class("heading")
        self.pack_start(header, False, False, 0)
        hint = Gtk.Label(label="Balanced tiers spread requests across all healthy keys (least-busy).")
        hint.set_xalign(0)
        hint.set_line_wrap(True)
        self.pack_start(hint, False, False, 0)

        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.pack_start(self.list_box, False, False, 0)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add = Gtk.Button(label="Add tier")
        add.connect("clicked", lambda _b: self._add_row("", False))
        btns.pack_start(add, False, False, 0)
        sp = Gtk.Label()
        sp.set_hexpand(True)
        btns.pack_start(sp, True, True, 0)
        save = Gtk.Button(label="Save tiers")
        save.get_style_context().add_class("suggested-action")
        save.connect("clicked", self._save)
        btns.pack_start(save, False, False, 0)
        self.pack_start(btns, False, False, 0)

        self.banner = Gtk.Label()
        self.banner.set_xalign(0)
        self.banner.set_line_wrap(True)
        self.pack_start(self.banner, False, False, 0)

    def reload(self):
        for ch in self.list_box.get_children():
            self.list_box.remove(ch)
        self.rows = []
        for t in read_tier_configs():
            self._add_row(t.get("name", ""), t.get("balanced", False))

    def _add_row(self, name="", balanced=False, _btn=None):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ne = Gtk.Entry()
        ne.set_text(name)
        ne.set_placeholder_text("tier name")
        ne.set_hexpand(True)
        cb = Gtk.CheckButton(label="Balanced")
        cb.set_active(balanced)
        rm = Gtk.Button(label="✕")
        rm.set_relief(Gtk.ReliefStyle.NONE)
        row.pack_start(ne, True, True, 0)
        row.pack_start(cb, False, False, 0)
        row.pack_start(rm, False, False, 0)
        self.list_box.pack_start(row, False, False, 0)
        self.rows.append((ne, cb, row))
        rm.connect("clicked", self._remove_row, row, ne, cb)
        self.list_box.show_all()

    def _remove_row(self, _btn, row, ne, cb):
        self.list_box.remove(row)
        self.rows = [r for r in self.rows if r[2] is not row]

    def _banner(self, msg):
        self.banner.set_text(msg)
        self.banner.set_visible(bool(msg))

    def _save(self, _):
        tiers = []
        seen = set()
        for ne, cb, _row in self.rows:
            nm = ne.get_text().strip()
            if not nm:
                self._banner("Tier name is required.")
                return
            if nm in seen:
                self._banner(f"Duplicate tier: {nm}")
                return
            seen.add(nm)
            tiers.append({"name": nm, "balanced": cb.get_active()})
        self._banner("saving …")

        def worker():
            try:
                write_tiers(tiers)
                GLib.idle_add(self._saved)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._failed, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _saved(self):
        self._banner("saved")
        self._log("tiers saved")

        def refresh():
            # Update the editor's tier dropdown too.
            return False

        GLib.idle_add(refresh)
        return False

    def _failed(self, msg):
        self._banner(f"save failed: {msg}")
        return False


# --------------------------------------------------------------------------
# Global models panel (one list for all subscriptions)
# --------------------------------------------------------------------------
class ModelsPanel(Gtk.Box):
    """Edit the single virtual=real model list applied to every subscription."""

    def __init__(self, on_save, log):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._on_save = on_save
        self._log = log
        self.rows = []  # list of (virtual_entry, real_entry, row_box, extra_dict)

        header = Gtk.Label(label="Models")
        header.set_xalign(0)
        header.get_style_context().add_class("heading")
        self.pack_start(header, False, False, 0)
        hint = Gtk.Label(
            label="One list for all subscriptions. Saving rewrites models: on every "
            "subscription. virtual = name your agent sends; real = name the provider expects."
        )
        hint.set_xalign(0)
        hint.set_line_wrap(True)
        self.pack_start(hint, False, False, 0)

        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.pack_start(self.list_box, False, False, 0)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        add = Gtk.Button(label="Add model")
        add.connect("clicked", lambda _b: self._add_row())
        btns.pack_start(add, False, False, 0)
        sp = Gtk.Label()
        sp.set_hexpand(True)
        btns.pack_start(sp, True, True, 0)
        save = Gtk.Button(label="Save models")
        save.get_style_context().add_class("suggested-action")
        save.connect("clicked", self._save)
        btns.pack_start(save, False, False, 0)
        self.pack_start(btns, False, False, 0)

        self.banner = Gtk.Label()
        self.banner.set_xalign(0)
        self.banner.set_line_wrap(True)
        self.pack_start(self.banner, False, False, 0)

    def reload(self):
        for ch in self.list_box.get_children():
            self.list_box.remove(ch)
        self.rows = []
        for m in read_global_models():
            extra = {k: v for k, v in m.items() if k not in ("virtual", "real")}
            self._add_row(str(m.get("virtual", "")), str(m.get("real", "")), extra)

    def _add_row(self, virtual="", real="", extra=None, _btn=None):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ve = Gtk.Entry()
        ve.set_text(virtual)
        ve.set_placeholder_text("virtual (agent sends)")
        ve.set_hexpand(True)
        eq = Gtk.Label(label="=")
        re_ = Gtk.Entry()
        re_.set_text(real)
        re_.set_placeholder_text("real (provider expects)")
        re_.set_hexpand(True)
        rm = Gtk.Button(label="✕")
        rm.set_relief(Gtk.ReliefStyle.NONE)
        row.pack_start(ve, True, True, 0)
        row.pack_start(eq, False, False, 0)
        row.pack_start(re_, True, True, 0)
        row.pack_start(rm, False, False, 0)
        self.list_box.pack_start(row, False, False, 0)
        self.rows.append((ve, re_, row, dict(extra or {})))
        rm.connect("clicked", self._remove_row, row)
        self.list_box.show_all()

    def _remove_row(self, _btn, row):
        self.list_box.remove(row)
        self.rows = [r for r in self.rows if r[2] is not row]

    def _banner(self, msg):
        self.banner.set_text(msg)
        self.banner.set_visible(bool(msg))

    def _save(self, _):
        if not self.rows:
            self._banner("At least one model is required.")
            return
        models = []
        seen = set()
        for ve, re_, _row, extra in self.rows:
            virt = ve.get_text().strip()
            real = re_.get_text().strip()
            if not virt or not real:
                self._banner("Every model needs both virtual and real.")
                return
            if virt in seen:
                self._banner(f"Duplicate virtual model: {virt}")
                return
            seen.add(virt)
            entry = {"virtual": virt, "real": real}
            entry.update(extra)
            models.append(entry)
        self._banner("saving …")

        def worker():
            try:
                write_global_models(models)
                GLib.idle_add(self._saved)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._failed, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _saved(self):
        self._banner("saved — applied to all subscriptions")
        self._log("global models saved")
        self._on_save()
        return False

    def _failed(self, msg):
        self._banner(f"save failed: {msg}")
        return False


# --------------------------------------------------------------------------
# Server settings panel
# --------------------------------------------------------------------------
class ServerPanel(Gtk.Box):
    """Edit server.bind / auth_token / TLS + raw-capture toggle."""

    def __init__(self, on_saved, log):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._on_saved = on_saved
        self._log = log

        header = Gtk.Label(label="Server settings")
        header.set_xalign(0)
        header.get_style_context().add_class("heading")
        self.pack_start(header, False, False, 0)

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)

        def row(label, widget, r):
            l = Gtk.Label(label=label)
            l.set_xalign(1)
            grid.attach(l, 0, r, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, r, 1, 1)

        self.bind = Gtk.Entry()
        row("Bind", self.bind, 0)
        self.token = Gtk.Entry()
        self.token.set_visibility(False)
        row("Auth token", self.token, 1)

        self.tls_enabled = Gtk.CheckButton(label="TLS enabled")
        grid.attach(self.tls_enabled, 1, 2, 1, 1)
        self.tls_cert = Gtk.Entry()
        row("TLS cert", self.tls_cert, 3)
        self.tls_key = Gtk.Entry()
        row("TLS key", self.tls_key, 4)

        self.raw_capture = Gtk.CheckButton(label="Raw debug capture")
        grid.attach(self.raw_capture, 1, 5, 1, 1)
        self.pack_start(grid, False, False, 0)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sp = Gtk.Label()
        sp.set_hexpand(True)
        btns.pack_start(sp, True, True, 0)
        save = Gtk.Button(label="Save server")
        save.get_style_context().add_class("suggested-action")
        save.connect("clicked", self._save)
        btns.pack_start(save, False, False, 0)
        self.pack_start(btns, False, False, 0)

        self.banner = Gtk.Label()
        self.banner.set_xalign(0)
        self.banner.set_line_wrap(True)
        self.pack_start(self.banner, False, False, 0)

    def reload(self):
        cfg, err = load_config()
        srv = cfg.get("server", {}) if isinstance(cfg, dict) else {}
        tls = srv.get("tls", {}) if isinstance(srv.get("tls"), dict) else {}
        self.bind.set_text(str(srv.get("bind", "")))
        self.token.set_text(str(srv.get("auth_token", "")))
        self.tls_enabled.set_active(bool(tls.get("enabled", False)))
        self.tls_cert.set_text(str(tls.get("cert", "")))
        self.tls_key.set_text(str(tls.get("key", "")))
        self.raw_capture.set_active(bool(srv.get("raw_capture", False)))

    def _banner(self, msg):
        self.banner.set_text(msg)
        self.banner.set_visible(bool(msg))

    def _save(self, _):
        bind = self.bind.get_text().strip()
        if not bind:
            self._banner("Bind is required.")
            return
        server = {
            "bind": bind,
            "auth_token": self.token.get_text().strip(),
            "tls": {
                "enabled": self.tls_enabled.get_active(),
                "cert": self.tls_cert.get_text().strip(),
                "key": self.tls_key.get_text().strip(),
            },
            "raw_capture": self.raw_capture.get_active(),
        }
        self._banner("saving …")

        def worker():
            try:
                write_server(server)
                GLib.idle_add(self._saved)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._failed, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _saved(self):
        self._banner("saved — restart to apply bind/TLS changes")
        self._log("server settings saved")
        self._on_saved()
        return False

    def _failed(self, msg):
        self._banner(f"save failed: {msg}")
        return False


# --------------------------------------------------------------------------
# Usage panel (read-only)
# --------------------------------------------------------------------------
class UsagePanel(Gtk.Box):
    def __init__(self, log):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._log = log
        header = Gtk.Label(label="Usage")
        header.set_xalign(0)
        header.get_style_context().add_class("heading")
        self.pack_start(header, False, False, 0)

        btn = Gtk.Button(label="Refresh usage")
        btn.connect("clicked", self._refresh)
        self.pack_start(btn, False, False, 0)

        self.view = Gtk.TextView()
        self.view.set_editable(False)
        self.view.set_monospace(True)
        sw = Gtk.ScrolledWindow()
        sw.set_vexpand(True)
        sw.add(self.view)
        self.pack_start(sw, True, True, 0)

    def _set(self, text):
        self.view.get_buffer().set_text(text)

    def _refresh(self, _):
        bind = read_bind()
        token = read_auth_token()
        self._set("loading …")

        def worker():
            text, err = fetch_usage(bind, token)
            GLib.idle_add(self._done, text, err)

        threading.Thread(target=worker, daemon=True).start()

    def _done(self, text, err):
        if err:
            self._set(f"error: {err}")
        else:
            self._set(text or "(empty)")
        return False


# --------------------------------------------------------------------------
# GTK main window
# --------------------------------------------------------------------------
class ControlWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="autobahn control")
        self.set_default_size(560, 680)
        self.set_border_width(16)
        self.connect("destroy", Gtk.main_quit)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(box)

        # Status row
        status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.dot = Gtk.Label(label="\u25cf")
        self.dot.set_markup(self._dot_markup(False))
        status_box.pack_start(self.dot, False, False, 0)
        self.status_lbl = Gtk.Label(label="checking …")
        self.status_lbl.set_xalign(0)
        status_box.pack_start(self.status_lbl, True, True, 0)
        box.pack_start(status_box, False, False, 0)

        # Service buttons
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.btn_start = Gtk.Button(label="Start")
        self.btn_stop = Gtk.Button(label="Stop")
        self.btn_restart = Gtk.Button(label="Restart")
        self.btn_start.connect("clicked", self._on_start)
        self.btn_stop.connect("clicked", self._on_stop)
        self.btn_restart.connect("clicked", self._on_restart)
        btn_box.pack_start(self.btn_start, True, True, 0)
        btn_box.pack_start(self.btn_stop, True, True, 0)
        btn_box.pack_start(self.btn_restart, True, True, 0)
        box.pack_start(btn_box, False, False, 0)

        # ---- Notebook: Health / Tiers / Server / Usage ----
        self.notebook = Gtk.Notebook()
        self.notebook.set_vexpand(True)
        box.pack_start(self.notebook, True, True, 0)

        # Health tab
        health_tab = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        health_tab.set_border_width(8)
        self.notebook.append_page(health_tab, Gtk.Label(label="Health"))

        health_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        health_title = Gtk.Label(label="Key health")
        health_title.set_xalign(0)
        health_title.get_style_context().add_class("heading")
        health_header.pack_start(health_title, True, True, 0)
        self.health_summary = Gtk.Label(label="")
        self.health_summary.set_xalign(1)
        health_header.pack_end(self.health_summary, False, False, 0)
        health_tab.pack_start(health_header, False, False, 0)
        hint = Gtk.Label(label="↑/↓ reorder priority (saved to config). Click a key for status; ⋯ to edit.")
        hint.set_xalign(0)
        health_tab.pack_start(hint, False, False, 0)

        self.health_grid = Gtk.Grid()
        self.health_grid.set_column_homogeneous(False)
        self.health_grid.set_row_spacing(4)
        self.health_grid.set_column_spacing(8)
        health_sw = Gtk.ScrolledWindow()
        health_sw.set_vexpand(True)
        health_sw.add(self.health_grid)
        health_tab.pack_start(health_sw, True, True, 0)

        self._key_rows = {}
        self._subs_cache = {}

        self.editor = SubscriptionEditor(
            on_save=self._do_save,
            on_cancel=self._editor_cancelled,
            on_remove=self._do_remove,
            on_control=self._do_control,
        )
        health_tab.pack_start(self.editor, False, False, 0)

        manage_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.btn_add = Gtk.Button(label="Add subscription")
        self.btn_add.connect("clicked", self._on_add)
        manage_box.pack_start(self.btn_add, True, True, 0)
        manage_box.pack_start(Gtk.Label(), False, False, 0)
        self.btn_reload = Gtk.Button(label="Restart service")
        self.btn_reload.connect("clicked", self._on_restart)
        self.btn_reload.set_relief(Gtk.ReliefStyle.NONE)
        self.btn_reload.set_hexpand(True)
        self.btn_reload.set_halign(Gtk.Align.FILL)
        manage_box.pack_start(self.btn_reload, True, True, 0)
        health_tab.pack_start(manage_box, False, False, 0)

        # Models / Tiers / Server / Usage tabs
        self.models_panel = ModelsPanel(on_save=self._models_saved, log=self._log_line)
        self.notebook.append_page(self.models_panel, Gtk.Label(label="Models"))
        self.tiers_panel = TiersPanel(on_save=self._tiers_saved, log=self._log_line)
        self.notebook.append_page(self.tiers_panel, Gtk.Label(label="Tiers"))
        self.server_panel = ServerPanel(on_saved=self._server_saved, log=self._log_line)
        self.notebook.append_page(self.server_panel, Gtk.Label(label="Server"))
        self.usage_panel = UsagePanel(log=self._log_line)
        self.notebook.append_page(self.usage_panel, Gtk.Label(label="Usage"))

        # Update row
        upd_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.btn_check = Gtk.Button(label="Check for updates")
        self.btn_update = Gtk.Button(label="Update & rebuild")
        self.btn_update.set_sensitive(False)
        self.btn_check.connect("clicked", self._on_check_update)
        self.btn_update.connect("clicked", self._on_apply_update)
        upd_box.pack_start(self.btn_check, True, True, 0)
        upd_box.pack_start(self.btn_update, True, True, 0)
        box.pack_start(upd_box, False, False, 0)

        self.update_lbl = Gtk.Label(label="")
        self.update_lbl.set_xalign(0)
        self.update_lbl.set_line_wrap(True)
        box.pack_start(self.update_lbl, False, False, 0)

        # Log view
        self.log = Gtk.TextView()
        self.log.set_editable(False)
        self.log.set_monospace(True)
        log_sw = Gtk.ScrolledWindow()
        log_sw.set_min_content_height(70)
        log_sw.add(self.log)
        box.pack_start(log_sw, False, False, 0)

        self.connect("key-press-event", self._on_key)

        self._active = False
        self._update_available = False
        self._bind = read_bind()
        self._order = [s.get("name") for s in load_subscriptions()[0]]
        self.editor.set_tiers(read_tiers())
        self.models_panel.reload()
        self.tiers_panel.reload()
        self.server_panel.reload()
        GLib.timeout_add_seconds(5, self._refresh_status)
        GLib.timeout_add_seconds(3, self._refresh_health)

    # ---- dots ----
    @staticmethod
    def _dot_markup(active):
        color = "#33cc4d" if active else "#cc3333"
        return f'<span foreground="{color}" size="20000">\u25cf</span>'

    @staticmethod
    def _state_dot_markup(state):
        color = STATE_COLORS.get(state, "#888888")
        return f'<span foreground="{color}" size="14000">\u25cf</span>'

    # ---- service status ----
    def _refresh_status(self):
        active, state = service_state()
        self._active = active
        self.status_lbl.set_text(f"autobahn: {state}")
        self.dot.set_markup(self._dot_markup(active))
        return True

    # ---- key health ----
    def _refresh_health(self):
        self._bind = read_bind()
        rows, err = fetch_status(self._bind)
        if err is not None:
            self.health_summary.set_text("proxy unreachable")
            if not self._key_rows:
                self._clear_health()
            return True

        self._sync_health_rows(rows)
        counts = {"healthy": 0, "cooling": 0, "dead": 0}
        for r in rows:
            counts[r.get("state", "unknown")] = counts.get(r.get("state", "unknown"), 0) + 1
        self.health_summary.set_text(
            f"{counts.get('healthy',0)} up · {counts.get('cooling',0)} cooling · {counts.get('dead',0)} down"
        )
        return True

    def _clear_health(self):
        for child in self.health_grid.get_children():
            self.health_grid.remove(child)
        self._key_rows = {}

    def _sync_health_rows(self, rows):
        names = {r["name"] for r in rows}
        for name in list(self._key_rows):
            if name not in names:
                rec = self._key_rows.pop(name)
                for w in (rec["dot"], rec["btn"], rec["edit"], rec["up"], rec["down"]):
                    self.health_grid.remove(w)

        rows = sorted(
            rows,
            key=lambda r: (STATE_ORDER.get(r.get("state"), 3), r.get("name", "")),
        )

        for idx, r in enumerate(rows):
            name = r.get("name", "?")
            state = r.get("state", "unknown")
            reason = r.get("reason", "")
            retry = r.get("retry_after", "")
            tip = f"{name}: {state}"
            if reason:
                tip += f" — {reason}"
            if retry:
                tip += f" (retry {retry})"

            if name in self._key_rows:
                rec = self._key_rows[name]
                for w in (rec["dot"], rec["btn"], rec["edit"], rec["up"], rec["down"]):
                    self.health_grid.remove(w)
            else:
                lbl = Gtk.Label()
                lbl.set_xalign(0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                btn = Gtk.Button()
                btn.add(lbl)
                up = Gtk.Button(label="\u2191")
                down = Gtk.Button(label="\u2193")
                rec = {
                    "dot": Gtk.Label(),
                    "btn": btn,
                    "lbl": lbl,
                    "edit": Gtk.Button(),
                    "up": up,
                    "down": down,
                }
                rec["btn"].connect("clicked", self._on_key_clicked, name)
                rec["edit"].connect("clicked", self._on_key_edit, name)
                up.connect("clicked", self._on_move, name, -1)
                down.connect("clicked", self._on_move, name, +1)
                self._key_rows[name] = rec

            for b in (rec["up"], rec["down"]):
                b.set_relief(Gtk.ReliefStyle.NONE)
            rec["dot"].set_markup(self._state_dot_markup(state))
            rec["btn"].set_tooltip_text(tip)
            rec["btn"].set_relief(Gtk.ReliefStyle.NONE)
            rec["btn"].set_halign(Gtk.Align.FILL)
            rec["lbl"].set_text(name)

            rec["edit"].set_label("\u22ef")
            rec["edit"].set_relief(Gtk.ReliefStyle.NONE)
            rec["edit"].set_tooltip_text(f"Edit {name}")
            rec["up"].set_tooltip_text(f"Move {name} up in priority")
            rec["down"].set_tooltip_text(f"Move {name} down in priority")

            self.health_grid.attach(rec["up"], 0, idx, 1, 1)
            self.health_grid.attach(rec["dot"], 1, idx, 1, 1)
            self.health_grid.attach(rec["btn"], 2, idx, 1, 1)
            self.health_grid.attach(rec["edit"], 3, idx, 1, 1)
            self.health_grid.attach(rec["down"], 4, idx, 1, 1)

        self.health_grid.show_all()

    def _on_key_clicked(self, _btn, name):
        for n, rec in self._key_rows.items():
            if n == name:
                self._log_line(rec["btn"].get_tooltip_text() or name)
                break

    def _on_key_edit(self, _btn, name):
        subs, err = load_subscriptions()
        self._subs_cache = {s.get("name"): s for s in subs if isinstance(s, dict)}
        sub = self._subs_cache.get(name)
        if sub is None:
            self._log_line(f"could not load config for {name}: {err or 'not found'}")
            return
        self.editor.open_edit(name, sub)

    def _on_move(self, _btn, name, delta):
        # Reorder the persisted config order, then push via /admin/reorder.
        subs, err = load_subscriptions()
        if err:
            self._log_line(f"reorder failed: {err}")
            return
        order = [s.get("name") for s in subs]
        if name not in order:
            return
        i = order.index(name)
        j = i + delta
        if j < 0 or j >= len(order):
            return
        order[i], order[j] = order[j], order[i]
        self._log_line(f"reorder: move {name} {'up' if delta < 0 else 'down'}")

        def worker():
            ok, err2 = admin_reorder(self._bind, order)
            GLib.idle_add(self._log_line, f"reorder: {'ok' if ok else err2}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_add(self, _):
        self.editor.open_new()

    # ---- editor callbacks ----
    def _do_save(self, sub, original_name):
        def worker():
            try:
                upsert_subscription(sub["name"], sub, original_name)
                GLib.idle_add(self._after_config_write, f"saved {sub['name']}")
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._after_config_write, f"save failed: {e}", True)

        threading.Thread(target=worker, daemon=True).start()

    def _do_remove(self, name):
        def worker():
            try:
                remove_subscription(name)
                GLib.idle_add(self._after_config_write, f"removed {name}")
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._after_config_write, f"remove failed: {e}", True)

        threading.Thread(target=worker, daemon=True).start()

    def _do_control(self, name, action):
        def worker():
            ok, err = admin_control(self._bind, name, action)
            GLib.idle_add(self._log_line, f"{action} {name}: {'ok' if ok else err}")

        threading.Thread(target=worker, daemon=True).start()

    def _after_config_write(self, msg, is_error=False):
        self._log_line(msg)
        if is_error:
            return False
        self.editor.close()
        self._log_line("reloading config …")
        self.editor.set_tiers(read_tiers())
        self._order = [s.get("name") for s in load_subscriptions()[0]]
        self._refresh_health()
        return False

    def _editor_cancelled(self):
        self._log_line("edit cancelled")

    # ---- panel callbacks ----
    def _models_saved(self):
        self._refresh_health()
        return False

    def _tiers_saved(self):
        self.editor.set_tiers(read_tiers())
        return False

    def _server_saved(self):
        self._bind = read_bind()
        return False

    # ---- log ----
    def _log_line(self, text):
        buf = self.log.get_buffer()
        buf.insert(buf.get_end_iter(), text + "\n")

    # ---- service actions ----
    def _service_action(self, action):
        self._log_line(f"$ systemctl --user {action} {SERVICE}")
        rc, out = systemctl(action)
        if out:
            self._log_line(out)
        self._log_line(f"(exit {rc})")
        self._refresh_status()

    def _on_start(self, _):
        threading.Thread(target=self._service_action, args=("start",), daemon=True).start()

    def _on_stop(self, _):
        threading.Thread(target=self._service_action, args=("stop",), daemon=True).start()

    def _on_restart(self, _):
        threading.Thread(target=self._service_action, args=("restart",), daemon=True).start()

    # ---- keyboard ----
    def _on_key(self, _w, ev):
        from gi.repository import Gdk

        key = ev.keyval
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and key == Gdk.KEY_s:
            if self.editor.get_reveal_child():
                self.editor._click_save(None)
            return True
        if ctrl and key == Gdk.KEY_n:
            self.editor.open_new()
            return True
        if key == Gdk.KEY_Escape and self.editor.get_reveal_child():
            self.editor.close()
            return True
        return False

    # ---- updates ----
    def _on_check_update(self, _):
        self.btn_check.set_sensitive(False)
        self.update_lbl.set_text("checking …")

        def worker():
            avail, msg = check_update()
            GLib.idle_add(self._update_done, avail, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _update_done(self, avail, msg):
        self._update_available = avail
        self.update_lbl.set_text(msg)
        self.btn_update.set_sensitive(avail)
        self.btn_check.set_sensitive(True)
        return False

    def _on_apply_update(self, _):
        self.btn_update.set_sensitive(False)
        self.btn_check.set_sensitive(False)
        self.update_lbl.set_text("updating …")

        def worker():
            try:
                apply_update(self._log_line)
                GLib.idle_add(self._update_done_apply, True, "update complete — restarted")
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._update_done_apply, False, f"update failed: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _update_done_apply(self, ok, msg):
        self.update_lbl.set_text(msg)
        self.btn_check.set_sensitive(True)
        self.btn_update.set_sensitive(False)
        self._refresh_status()
        return False


def main():
    if "--version" in sys.argv[1:] or "-V" in sys.argv[1:]:
        print(f"autobahn-control {VERSION}")
        return
    win = ControlWindow()
    win.set_title(f"autobahn-control {VERSION}")
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()