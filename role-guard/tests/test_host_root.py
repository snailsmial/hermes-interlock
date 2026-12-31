"""Host root fallback contract for role-guard (#51)."""

from __future__ import annotations

import sys
from pathlib import Path

import policy
import pytest


def test_hermes_root_uses_windows_localappdata_without_hermes_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", "/srv/LocalAppData")
    assert policy.hermes_root() == Path("/srv/LocalAppData/hermes")


def test_hermes_root_windows_fallback_without_localappdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/home/alice"))
    assert policy.hermes_root() == Path("/home/alice/AppData/Local/hermes")
