"""Host plugin settings contract for batch-integrate (#55, #51)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml
from batch_integrate import config


def test_plugin_manifest_declares_only_settings_the_module_reads_through_host_config() -> None:
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8"))
    declared = set(manifest.get("config_schema") or {})
    assert declared == set(config.HOST_CONFIG_KEYS) == set()


def test_hermes_root_uses_windows_localappdata_without_hermes_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", "/srv/LocalAppData")
    assert config.hermes_root() == Path("/srv/LocalAppData/hermes")


def test_hermes_root_windows_fallback_without_localappdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/home/alice"))
    assert config.hermes_root() == Path("/home/alice/AppData/Local/hermes")
