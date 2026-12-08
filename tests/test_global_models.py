"""Headless tests for the global-models helpers (Gtk is stubbed)."""

import os
import sys
import types

import pytest
import yaml

# Stub PyGObject before importing the app module: logic tests must not
# need a display or the Gtk typelibs.
_gi = types.ModuleType("gi")
_gi.require_version = lambda *a, **k: None
_repo = types.ModuleType("gi.repository")


class _Widget:
    def __init__(self, *a, **k):
        pass


class _GtkModule(types.ModuleType):
    """Any Gtk.* attribute resolves to a throwaway widget class."""

    def __getattr__(self, name):
        cls = type(name, (_Widget,), {})
        setattr(self, name, cls)
        return cls


_repo.Gtk = _GtkModule("Gtk")
_repo.GLib = types.SimpleNamespace(idle_add=lambda *a, **k: None)
_repo.Pango = types.SimpleNamespace()
_gi.repository = _repo
sys.modules.setdefault("gi", _gi)
sys.modules.setdefault("gi.repository", _repo)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import autobahn_control as ac  # noqa: E402


@pytest.fixture()
def cfg_path(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    data = {
        "server": {"bind": "127.0.0.1:8787", "auth_token": "tok"},
        "subscriptions": [
            {
                "name": "a",
                "provider": "openrouter",
                "tier": "flagship",
                "openai": {"base_url": "https://openrouter.ai/api/v1", "key": "k1"},
                "models": [{"virtual": "m1", "real": "m1", "context_length": 64000}],
            },
            {
                "name": "b",
                "provider": "openrouter",
                "tier": "flagship",
                "openai": {"base_url": "https://openrouter.ai/api/v1", "key": "k2"},
                "model": "x/y:free",
            },
        ],
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(ac, "CONFIG_PATH", str(path))
    return path


def _load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_read_global_models_from_first_sub(cfg_path):
    models = ac.read_global_models()
    assert models == [{"virtual": "m1", "real": "m1", "context_length": 64000}]


def test_read_global_models_fallback_default(cfg_path):
    data = _load(cfg_path)
    for s in data["subscriptions"]:
        s.pop("models", None)
        s.pop("model", None)
    cfg_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert ac.read_global_models() == ac.DEFAULT_MODELS


def test_write_global_models_applies_to_all(cfg_path):
    ac.write_global_models(ac.DEFAULT_MODELS)
    out = _load(cfg_path)
    assert out["server"]["auth_token"] == "tok"
    for s in out["subscriptions"]:
        assert s["models"] == ac.DEFAULT_MODELS
        assert "model" not in s
        assert s["openai"]["key"]


def test_write_global_models_rejects_duplicates(cfg_path):
    before = cfg_path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError):
        ac.write_global_models(
            [{"virtual": "a", "real": "b"}, {"virtual": "a", "real": "c"}]
        )
    assert cfg_path.read_text(encoding="utf-8") == before


def test_write_global_models_rejects_empty(cfg_path):
    with pytest.raises(RuntimeError):
        ac.write_global_models([])


def test_version_file_matches_module():
    with open(os.path.join(os.path.dirname(__file__), "..", "VERSION")) as f:
        assert f.read().strip() == ac.VERSION == "0.2.0"
