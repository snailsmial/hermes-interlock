"""GH #19: Windows path spellings must hit the same control protections as POSIX."""

from __future__ import annotations

import ntpath
import posixpath

import policy as policy_module
import pytest
from policy import Config, Policy
from roleguard_support import LEGACY_KEYS

WINDOWS_ROOT = r"C:\Users\agent\.hermes"
POSIX_ROOT = "/Users/agent/.hermes"
SPELLINGS = ("backslash", "forward", "mixed", "case")

ROWS = (
    ("role-guard.yaml", "default", "CONTROL_WRITE"),
    ("plugins/role-guard/policy.py", "default", "CONTROL_CODE"),
    ("role-guard.yaml", "builder", "CONTROL_WRITE"),
    ("plugins/role-guard/policy.py", "builder", "CONTROL_CODE"),
    ("config.yaml", "builder", "CONTROL_WRITE"),
    ("SOUL.md", "builder", "CONTROL_WRITE"),
    ("orchestration.json", "default", "CONTROL_WRITE"),
    ("orchestration.json", "builder", "CONTROL_WRITE"),
)

PATTERN_KINDS = (
    ("role-guard.yaml", "always"),
    ("orchestration.json", "always"),
    ("plugins/role-guard/policy.py", "code"),
    ("config.yaml", "worker"),
    ("SOUL.md", "worker"),
)


@pytest.fixture()
def windows_paths(monkeypatch):
    monkeypatch.setattr(policy_module, "_PATH", ntpath)


@pytest.fixture()
def posix_paths(monkeypatch):
    monkeypatch.setattr(policy_module, "_PATH", posixpath)


def _policy(root: str, **overrides: object) -> Policy:
    data: dict[str, object] = dict(LEGACY_KEYS)
    data.setdefault("scratch_roots", [])
    data.update(overrides)
    return Policy(Config.from_mapping(data), root=root, env={"HERMES_HOME": root})


def _windows_spellings(rel: str) -> dict[str, str]:
    parts = rel.split("/")
    return {
        "backslash": WINDOWS_ROOT + "\\" + "\\".join(parts),
        "forward": WINDOWS_ROOT.replace("\\", "/") + "/" + "/".join(parts),
        "mixed": "C:/Users\\agent\\.hermes/" + "\\".join(parts),
        "case": "c:\\USERS\\Agent\\.HERMES\\" + "\\".join(part.upper() for part in parts),
    }


@pytest.mark.parametrize("style", SPELLINGS)
def test_norm_returns_canonical_windows_form(windows_paths, style):
    for rel in ("role-guard.yaml", "plugins/role-guard/policy.py", "config.yaml", "SOUL.md"):
        path = _windows_spellings(rel)[style]
        assert policy_module._norm(path) == path.replace("\\", "/")


def test_norm_collapses_dot_segments_on_windows(windows_paths):
    path = r"C:\Users\agent\.hermes\plugins\..\role-guard.yaml"
    assert policy_module._norm(path) == "C:/Users/agent/.hermes/role-guard.yaml"


def test_under_uses_the_canonical_windows_form(windows_paths):
    assert policy_module._under(r"C:\Users\agent\.hermes\config.yaml", WINDOWS_ROOT)
    assert policy_module._under("C:/Users\\AGENT/.hermes/config.yaml", WINDOWS_ROOT)
    assert not policy_module._under(r"C:\Users\agent\.hermes-other\config.yaml", WINDOWS_ROOT)
    assert not policy_module._under(r"D:\Users\agent\.hermes\config.yaml", WINDOWS_ROOT)


@pytest.mark.parametrize(("rel", "profile", "code"), ROWS)
@pytest.mark.parametrize("style", SPELLINGS)
def test_windows_control_path_rows_match_posix_codes(windows_paths, rel, profile, code, style):
    pol = _policy(WINDOWS_ROOT)
    path = _windows_spellings(rel)[style]
    assert pol.evaluate("write_file", {"path": path}, profile).code == code, (rel, profile, style, path)


@pytest.mark.parametrize(("rel", "kind"), PATTERN_KINDS)
@pytest.mark.parametrize("style", SPELLINGS)
def test_pattern_hit_accepts_windows_spellings(windows_paths, rel, kind, style):
    pol = _policy(WINDOWS_ROOT)
    assert pol.pattern_hit(_windows_spellings(rel)[style], kind)


@pytest.mark.parametrize("style", SPELLINGS)
def test_read_paths_are_normalized_on_windows(windows_paths, style):
    pol = _policy(WINDOWS_ROOT, protected_read_patterns=[r"receipt\.key$"])
    path = _windows_spellings("secrets/receipt.key")[style]
    assert pol.evaluate("read_file", {"path": path}, "builder").code == "READ_BLOCKED"


@pytest.mark.parametrize(("rel", "profile", "code"), ROWS)
def test_posix_flavour_rows_keep_their_codes(posix_paths, rel, profile, code):
    pol = _policy(POSIX_ROOT)
    path = POSIX_ROOT + "/" + rel
    assert pol.evaluate("write_file", {"path": path}, profile).code == code


def test_posix_flavour_matching_stays_case_sensitive(posix_paths):
    pol = _policy(POSIX_ROOT)
    assert pol.pattern_hit(POSIX_ROOT + "/ROLE-GUARD.YAML", "always") == ""
