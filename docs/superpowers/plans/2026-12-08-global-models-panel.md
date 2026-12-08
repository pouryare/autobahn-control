# Global Models Panel Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Edit one global `virtual`/`real` model list in autobahn-control and apply it to every subscription, instead of setting models per subscription.

**Architecture:** Add `read_global_models()` / `write_global_models(models)` beside the existing subscription helpers in `autobahn_control.py`, reusing `render_subscriptions_block()` + `safe_write_config()` (backup + validate + atomic replace). Add a `ModelsPanel` notebook tab modeled on `TiersPanel` (rows of entries, Add/Remove, Save). Remove the per-subscription Models `Gtk.TextView` from `SubscriptionEditor`; `_collect()` stamps `read_global_models()` onto the subscription being saved.

**Tech Stack:** Python 3, GTK3 (PyGObject), PyYAML. Single file: `autobahn_control.py`.

**Spec:** Approved in conversation 2026-12-08 (approach A; initial models are just the two identity mappings below, no `auto` alias).

## Global Constraints

- Initial global models, exactly:
  - `{"virtual": "meta/muse-ember-1.1:free", "real": "meta/muse-ember-1.1:free"}`
  - `{"virtual": "nvidia/nemotron-3-ultra-550b-a55b:free", "real": "nvidia/nemotron-3-ultra-550b-a55b:free"}`
- One list for all subscriptions: saving overwrites `models:` on every subscription and drops any `model:` shorthand.
- Validation: at least one row; both fields non-empty; no duplicate `virtual`.
- Preserve all other config/subscription keys untouched (existing surgical block replace).

## Review Focus

- Empty/duplicate rows in the panel must be rejected before any write.
- A subscription using the `model:` shorthand must end up with explicit `models:` only.
- Extra `ModelMap` keys (`context_length`, `max_output_tokens`) on the first subscription must survive a panel round-trip.
- Editing a subscription in the old editor must not wipe its models (it now inherits the global list).
- Live config must be backed up by `safe_write_config()` before the one-time apply.

---

### Task 1: Global models storage + panel + editor change

**Files:**
- Modify: `autobahn_control.py` (helpers after `load_subscriptions()`; `SubscriptionEditor` UI/`open_new`/`open_edit`/`_collect`; new `ModelsPanel` after `TiersPanel`; `ControlWindow` notebook wiring + `_models_saved`)

**Interfaces:**
- Produces: `DEFAULT_MODELS: list[dict]`, `read_global_models() -> list[dict]`, `write_global_models(models: list[dict]) -> None`, `ModelsPanel(on_save, log)` with `reload()`.

- [ ] **Step 1: Add helpers** — `read_global_models()` returns a copy of the first subscription's `models` (dicts only), else `DEFAULT_MODELS`. `write_global_models()` validates, deep-copies subs, sets `models`, pops `model`, rewrites the `subscriptions:` block via `safe_write_config()`.
- [ ] **Step 2: Add `ModelsPanel`** — copy `TiersPanel` structure: header, hint ("applies to all subscriptions"), rows `(virtual_entry, real_entry, row_box)`, Add model / Save models buttons, banner, threaded save.
- [ ] **Step 3: Wire tab** — `self.models_panel = ModelsPanel(on_save=self._models_saved, log=self._log_line)`, append after Health tab, `reload()` at startup; `_models_saved()` refreshes health rows.
- [ ] **Step 4: Remove per-sub Models field** — delete the `Gtk.TextView` block, its uses in `open_new`/`open_edit`, and the parse loop in `_collect()`; `_collect()` uses `read_global_models()`.
- [ ] **Step 5: Verify on a temp config** — `python3 -m py_compile autobahn_control.py`; import with `AUTOBRAHN_CONFIG` pointing at a copy of the live config, call `write_global_models(DEFAULT_MODELS)`, assert every subscription's `models` equals `DEFAULT_MODELS`, no `model:` key remains, other keys unchanged.
- [ ] **Step 6: Apply to live config** — run the same call against `~/.config/autobahn/config.yaml`; verify with `grep` and `GET /v1/models`.
- [ ] **Step 7: Commit** — `git add autobahn_control.py docs/superpowers/plans/2026-12-08-global-models-panel.md && git commit -m "feat: global models panel applying one model list to all subscriptions"`
