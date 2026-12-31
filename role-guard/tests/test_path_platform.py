"""GH #19: Windows path spellings must hit the same control protections as POSIX."""

from __future__ import annotations

import ntpath
import posixpath
from collections.abc import Mapping

import policy as policy_module
import pytest
from policy import Config, Policy
from roleguard_support import LEGACY_KEYS

WINDOWS_ROOT = r"C:\Users\agent\.hermes"
POSIX_ROOT = "/Users/agent/.hermes"
SPELLINGS = ("backslash", "forward", "mixed", "case")
PROFILES = ("default", "builder", "reviewer", "orchestrator", "scout", "unmapped")
SHELL_TEMPLATES = (
    "cat {key}",
    "cat <{key}",
    'cat "{key}"',
    "head -n 1 {key}",
    "grep . {key}",
    "sed -n 1p {key}",
    "base64 {key}",
    "python3 -c 'print(1)' {key}",
    "cat $HERMES_HOME/worktree-gate/receipt.key",
)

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


def _policy(root: str, env: Mapping[str, str] | None = None, **overrides: object) -> Policy:
    data: dict[str, object] = dict(LEGACY_KEYS)
    data.setdefault("scratch_roots", [])
    data.update(overrides)
    return Policy(Config.from_mapping(data), root=root, env={"HERMES_HOME": root, **(env or {})})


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


@pytest.mark.parametrize(("rel", "profile", "code"), ROWS)
def test_posix_flavour_normalizes_backslash_root_spellings(posix_paths, rel, profile, code):
    pol = _policy(POSIX_ROOT.replace("/", "\\"))
    path = POSIX_ROOT + "/" + rel
    assert pol.evaluate("write_file", {"path": path}, profile).code == code


def test_posix_flavour_matching_stays_case_sensitive(posix_paths):
    pol = _policy(POSIX_ROOT)
    assert pol.pattern_hit(POSIX_ROOT + "/ROLE-GUARD.YAML", "always") == ""


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("template", SHELL_TEMPLATES)
def test_windows_shell_key_reads_are_blocked_for_every_profile(windows_paths, profile, template):
    pol = _policy(WINDOWS_ROOT)
    key = _windows_spellings("worktree-gate/receipt.key")["backslash"]
    decision = pol.evaluate("terminal", {"command": template.format(key=key)}, profile)
    assert decision.code == "READ_BLOCKED", (profile, template)


@pytest.mark.parametrize("style", SPELLINGS)
@pytest.mark.parametrize("template", SHELL_TEMPLATES)
def test_windows_shell_key_read_spellings_are_blocked(windows_paths, style, template):
    pol = _policy(WINDOWS_ROOT)
    key = _windows_spellings("worktree-gate/receipt.key")[style]
    assert pol.evaluate("terminal", {"command": template.format(key=key)}, "builder").code == "READ_BLOCKED"


WINDOWS_QUOTED_SHELL_KEY_READS = (
    'cat "$HERMES_HOME"/worktree-gate/receipt.key',
    r'cat "$HERMES_HOME"\worktree-gate\receipt.key',
    r'cat "C:\Users\agent\.hermes"\worktree-gate\receipt.key',
    "cat 'C:/Users/agent/.hermes/worktree-gate/'receipt.key",
    'cat C:/Users/agent/.hermes/worktree-gate/receipt.ke"y"',
    r"cat C:/Users/agent/.hermes/worktree-gate/receipt\.key",
)


@pytest.mark.parametrize("profile", ("default", "builder"))
@pytest.mark.parametrize("command", WINDOWS_QUOTED_SHELL_KEY_READS)
def test_windows_quoted_shell_key_reads_are_blocked(windows_paths, profile, command):
    pol = _policy(WINDOWS_ROOT)
    decision = pol.evaluate("terminal", {"command": command}, profile)
    assert decision.code == "READ_BLOCKED", (profile, command)


def test_windows_relocated_keys_are_blocked(windows_paths):
    pol = _policy(WINDOWS_ROOT, env={"HERMES_GATE_STATE_DIR": r"D:\gate-state"})
    assert pol.evaluate("terminal", {"command": r"cat D:\gate-state\receipt.key"}, "builder").code == "READ_BLOCKED"

    pol = _policy(WINDOWS_ROOT, env={"HERMES_GATE_EVIDENCE_KEY_FILE": r"D:\keys\custom.key"})
    for profile in ("default", "builder"):
        assert pol.evaluate("terminal", {"command": r"cat D:\keys\custom.key"}, profile).code == "READ_BLOCKED"


def test_windows_shared_config_relocated_key_is_blocked(windows_paths, tmp_path):
    root = tmp_path / "hermes"
    root.mkdir()
    (root / "worktree-gate.yaml").write_text("state_dir: D:\\gate-state\n", encoding="utf-8")
    pol = _policy(str(root))
    assert pol.evaluate("terminal", {"command": r"cat D:\gate-state\receipt.key"}, "builder").code == "READ_BLOCKED"


def test_windows_long_path_prefix_key_reads_are_blocked(windows_paths):
    pol = _policy(WINDOWS_ROOT)
    long_key = r"\\?\C:\Users\agent\.hermes\worktree-gate\receipt.key"
    assert pol.evaluate("read_file", {"path": long_key}, "builder").code == "READ_BLOCKED"
    assert pol.evaluate("terminal", {"command": f"cat {long_key}"}, "builder").code == "READ_BLOCKED"

    pol = _policy(WINDOWS_ROOT, env={"HERMES_GATE_EVIDENCE_KEY_FILE": r"\\?\D:\keys\custom.key"})
    assert pol.evaluate("read_file", {"path": r"D:\keys\custom.key"}, "builder").code == "READ_BLOCKED"
    assert pol.evaluate("terminal", {"command": r"cat D:\keys\custom.key"}, "builder").code == "READ_BLOCKED"


def test_windows_relative_and_dotdot_key_reads_are_blocked(windows_paths):
    pol = _policy(WINDOWS_ROOT)
    workdir = WINDOWS_ROOT
    for command in (r"cat worktree-gate\receipt.key", r"cat .\worktree-gate\receipt.key"):
        decision = pol.evaluate("terminal", {"command": command, "workdir": workdir}, "builder")
        assert decision.code == "READ_BLOCKED", command
    dotdot = pol.evaluate(
        "terminal",
        {"command": r"cat ..\worktree-gate\receipt.key", "workdir": WINDOWS_ROOT + r"\kanban"},
        "builder",
    )
    assert dotdot.code == "READ_BLOCKED"
