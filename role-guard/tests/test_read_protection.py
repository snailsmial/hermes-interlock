"""GH #20: the worktree-gate receipt key is always read-protected."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from roleguard_support import make_role_policy

PROFILES = ("default", "builder", "reviewer", "orchestrator", "scout", "unmapped")


@pytest.mark.parametrize("profile", PROFILES)
def test_default_receipt_key_read_is_blocked_for_every_profile(host, profile):
    root, _, _ = host
    pol = make_role_policy(host, protected_read_patterns=[])
    key = str(root / "worktree-gate" / "receipt.key")
    for tool, field in (("read_file", "path"), ("read_file", "file_path"), ("search_files", "path")):
        decision = pol.evaluate(tool, {field: key}, profile)
        assert decision.code == "READ_BLOCKED", (profile, tool, field)


def test_user_read_patterns_extend_the_key_protection(host):
    root, _, _ = host
    pol = make_role_policy(host, protected_read_patterns=[r"/secrets\.txt$"])
    assert pol.evaluate("read_file", {"path": str(root / "secrets.txt")}, "builder").code == "READ_BLOCKED"
    assert (
        pol.evaluate("read_file", {"path": str(root / "worktree-gate" / "receipt.key")}, "builder").code
        == "READ_BLOCKED"
    )


def _with_env(host, **extra):
    root, ws, env = host
    return root, ws, {**env, **extra}


@pytest.mark.parametrize("profile", ("default", "builder", "reviewer"))
def test_configured_state_dir_key_is_protected(host, tmp_path, profile):
    state = tmp_path / "gate-state"
    pol = make_role_policy(_with_env(host, HERMES_GATE_STATE_DIR=str(state)), protected_read_patterns=[])
    key = str(state / "receipt.key")
    assert pol.evaluate("read_file", {"path": key}, profile).code == "READ_BLOCKED"
    assert pol.evaluate("read_file", {"path": str(state / "receipts" / "other.json")}, profile).allowed


@pytest.mark.parametrize("name", ("HERMES_GATE_EVIDENCE_KEY_FILE", "HERMES_REVIEW_EVIDENCE_KEY_FILE"))
def test_configured_evidence_key_file_env_is_protected(host, tmp_path, name):
    key_file = tmp_path / "keys" / "custom.key"
    pol = make_role_policy(_with_env(host, **{name: str(key_file)}), protected_read_patterns=[])
    assert pol.evaluate("read_file", {"path": str(key_file)}, "builder").code == "READ_BLOCKED"
    assert pol.evaluate("read_file", {"path": str(key_file)}, "default").code == "READ_BLOCKED"


def test_shared_state_dir_key_is_protected(host, tmp_path):
    root, _, _ = host
    state = tmp_path / "shared-state"
    (root / "worktree-gate.yaml").write_text(f"state_dir: {state}\n", encoding="utf-8")
    pol = make_role_policy(host, protected_read_patterns=[])
    assert pol.evaluate("read_file", {"path": str(state / "receipt.key")}, "builder").code == "READ_BLOCKED"
    assert (
        pol.evaluate("read_file", {"path": str(root / "worktree-gate" / "receipt.key")}, "builder").code
        == "READ_BLOCKED"
    )
    assert pol.evaluate("read_file", {"path": str(state / "receipts" / "other.json")}, "builder").allowed


def test_shared_evidence_key_file_is_protected(host, tmp_path):
    root, _, _ = host
    key_file = tmp_path / "shared-keys" / "host.key"
    (root / "worktree-gate.yaml").write_text(f"evidence_key_file: {key_file}\n", encoding="utf-8")
    pol = make_role_policy(host, protected_read_patterns=[])
    assert pol.evaluate("read_file", {"path": str(key_file)}, "builder").code == "READ_BLOCKED"
    assert pol.evaluate("read_file", {"path": str(key_file)}, "default").code == "READ_BLOCKED"


def test_malformed_shared_gate_config_keeps_default_key_protected(host):
    root, ws, _ = host
    (root / "worktree-gate.yaml").write_text("state_dir: [unterminated\n", encoding="utf-8")
    pol = make_role_policy(host)
    assert pol.evaluate("read_file", {"path": str(root / "worktree-gate" / "receipt.key")}, "builder").code == (
        "READ_BLOCKED"
    )
    assert pol.evaluate("read_file", {"path": str(ws / "src" / "app.py")}, "builder").allowed


def test_relative_and_dotdot_read_paths_are_normalized(host, monkeypatch):
    root, ws, _ = host
    pol = make_role_policy(host)
    key = root / "worktree-gate" / "receipt.key"
    monkeypatch.chdir(root)
    assert pol.evaluate("read_file", {"path": "worktree-gate/receipt.key"}, "builder").code == "READ_BLOCKED"
    assert pol.evaluate("read_file", {"file_path": "./x/../worktree-gate/receipt.key"}, "builder").code == (
        "READ_BLOCKED"
    )
    monkeypatch.chdir(ws)
    relative = str(Path(os.path.relpath(key, ws)))
    assert pol.evaluate("read_file", {"path": relative}, "builder").code == "READ_BLOCKED"


def test_relative_shared_state_dir_key_is_normalized(host, monkeypatch):
    root, _, _ = host
    (root / "worktree-gate.yaml").write_text("state_dir: state\n", encoding="utf-8")
    monkeypatch.chdir(root)
    pol = make_role_policy(host, protected_read_patterns=[])
    assert pol.evaluate("read_file", {"path": "state/./receipt.key"}, "builder").code == "READ_BLOCKED"
    assert pol.evaluate("read_file", {"path": str(root / "state" / "receipt.key")}, "builder").code == "READ_BLOCKED"


def test_user_patterns_match_normalized_read_paths(host, monkeypatch):
    root, _, _ = host
    pol = make_role_policy(host, protected_read_patterns=[r"/secrets\.txt$"])
    monkeypatch.chdir(root)
    assert pol.evaluate("read_file", {"path": "./nested/../secrets.txt"}, "builder").code == "READ_BLOCKED"


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    "template",
    (
        "cat {key}",
        "cat <{key}",
        "head -n 1 {key}",
        "grep . {key}",
        "sed -n 1p {key}",
        "base64 {key}",
        "python3 -c 'print(1)' {key}",
        "cat $HERMES_HOME/worktree-gate/receipt.key",
    ),
)
def test_obvious_shell_key_reads_are_blocked(host, profile, template):
    root, _, _ = host
    pol = make_role_policy(host, protected_read_patterns=[])
    key = str(root / "worktree-gate" / "receipt.key")
    decision = pol.evaluate("terminal", {"command": template.format(key=key)}, profile)
    assert decision.code == "READ_BLOCKED", (profile, template)


def test_relative_shell_key_reads_are_normalized(host, monkeypatch):
    root, _, _ = host
    pol = make_role_policy(host, protected_read_patterns=[])
    monkeypatch.chdir(root / "kanban")
    assert pol.evaluate("terminal", {"command": "cat ../worktree-gate/receipt.key"}, "builder").code == "READ_BLOCKED"
    decision = pol.evaluate(
        "terminal",
        {"command": "cat receipt.key", "workdir": str(root / "worktree-gate")},
        "builder",
    )
    assert decision.code == "READ_BLOCKED"


def test_obvious_shell_read_of_configured_key_is_blocked(host, tmp_path):
    key_file = tmp_path / "keys" / "custom.key"
    pol = make_role_policy(_with_env(host, HERMES_GATE_EVIDENCE_KEY_FILE=str(key_file)), protected_read_patterns=[])
    assert pol.evaluate("terminal", {"command": f"cat {key_file}"}, "default").code == "READ_BLOCKED"


def test_gate_binary_can_still_use_the_key(host):
    root, _, _ = host
    key = str(root / "worktree-gate" / "receipt.key")
    pol = make_role_policy(host, protected_read_patterns=[])
    for profile in ("builder", "default"):
        for command in (
            "hermes gate verify demo",
            f"hermes gate verify demo --key-file {key}",
            f"hermes gate keygen --out {key}",
        ):
            assert pol.evaluate("terminal", {"command": command}, profile).allowed, (profile, command)


def test_benign_shell_commands_are_not_read_blocked(host):
    root, ws, _ = host
    pol = make_role_policy(host, protected_read_patterns=[])
    assert pol.evaluate("terminal", {"command": f"cat {ws / 'src' / 'app.py'}"}, "builder").allowed
    assert pol.evaluate("terminal", {"command": f"ls {root / 'worktree-gate'}"}, "builder").allowed
    assert pol.evaluate("terminal", {"command": "echo receipt.key"}, "builder").allowed
