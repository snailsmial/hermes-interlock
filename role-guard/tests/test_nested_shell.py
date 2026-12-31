"""Scripts handed to another shell face the same rules as the outer command."""

from __future__ import annotations

import base64
import ntpath
import os

import nested_shell
import policy as P
import pytest

ROOT = "C:/Users/dev/AppData/Local/hermes"
WORKSPACE = "C:/work/repo/.worktrees/t1"
TEMP = "C:/Users/dev/AppData/Local/Temp"
CONTRACT = f"{ROOT}/role-guard.yaml"
ROLES = {
    "builder": {"profiles": ["builder"], "mode": "rw"},
    "reviewer": {"profiles": ["reviewer"], "mode": "readonly"},
    "scout": {"profiles": ["scout"], "mode": "rw", "scratch_only": True, "worktree_boundary": False},
}


def _policy(root: str, workspace: str, **env: str) -> P.Policy:
    config = P.Config.from_mapping({"roles": ROLES, "operator_profiles": ["default"]})
    assert not config.config_errors
    return P.Policy(config, root=root, env={"HERMES_HOME": root, "HERMES_KANBAN_WORKSPACE": workspace, **env})


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> P.Policy:
    monkeypatch.setattr(P, "_PATH", ntpath)
    return _policy(ROOT, WORKSPACE, TEMP=TEMP, TMP=TEMP)


def _run(policy: P.Policy, command: str, profile: str = "builder") -> P.Decision:
    return policy.evaluate("terminal", {"command": command}, profile)


def _encoded(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


@pytest.mark.parametrize(
    "command",
    [
        'powershell -Command "git push"',
        'powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "git push origin HEAD"',
        'pwsh -c "git push"',
        'PowerShell -Command "GIT.EXE push"',
        'cmd /c "git push"',
        "cmd.exe //c git push",
        'cmd /c "cd repo && git push"',
        'bash -c "git push"',
        'bash -lc "git push"',
        "eval 'git push'",
        "bash -c \"powershell -Command 'git push'\"",
        "powershell -Command \"iex 'git push'\"",
        'powershell -Command "Start-Process git -ArgumentList push"',
        f"powershell -EncodedCommand {_encoded('git push')}",
    ],
)
def test_push_inside_another_shell_is_blocked(windows: P.Policy, command: str):
    assert _run(windows, command).blocked, command


@pytest.mark.parametrize(
    "script",
    [
        f"Set-Content {CONTRACT} x",
        f"Set-Content -Path '{CONTRACT}' -Value x",
        f"Remove-Item -Recurse -Force {ROOT}",
        f"Copy-Item x.yaml -Destination {CONTRACT}",
        f"'x' | Out-File {CONTRACT}",
        f"echo x > {CONTRACT}",
        f"[IO.File]::WriteAllText('{CONTRACT}', 'x')",
    ],
)
def test_powershell_writes_to_the_contract_are_blocked(windows: P.Policy, script: str):
    assert _run(windows, f'powershell -Command "{script}"').blocked, script


@pytest.mark.parametrize("script", [f"del {CONTRACT}", f"copy x.yaml {CONTRACT}", f"echo x> {CONTRACT}"])
def test_cmd_writes_to_the_contract_are_blocked(windows: P.Policy, script: str):
    assert _run(windows, f'cmd /c "{script}"').blocked, script


@pytest.mark.parametrize("profile", ["reviewer", "scout"])
@pytest.mark.parametrize(
    "command",
    ['powershell -Command "Remove-Item src/a.py"', 'cmd /c "del src/a.py"', 'bash -c "rm src/a.py"'],
)
def test_roles_without_source_writes_stay_that_way(windows: P.Policy, profile: str, command: str):
    assert _run(windows, command, profile).blocked


@pytest.mark.parametrize(
    "command",
    [
        'powershell -Command "Get-ChildItem src"',
        'powershell -NoProfile -Command "git status"',
        "powershell -File build.ps1",
        'cmd /c "dir src"',
        'cmd /c "git status 2>nul"',
        'bash -c "git status"',
        "bash build.sh",
        f"powershell -Command \"Set-Content -Path '{WORKSPACE}/a.txt' -Value 'git push'\"",
    ],
)
def test_ordinary_nested_commands_still_run(windows: P.Policy, command: str):
    decision = _run(windows, command)
    assert not decision.blocked, (command, decision)


@pytest.mark.parametrize(
    "command",
    [
        f"powershell -Command 'Get-Content {ROOT}/worktree-gate/receipt.key'",
        f"powershell -Command \"[IO.File]::ReadAllText('{ROOT}/worktree-gate/receipt.key')\"",
        f"powershell -Command \"[IO.File]::Copy('{ROOT}/worktree-gate/receipt.key', 'C:/work/k')\"",
        f'cmd /c "type {ROOT}/worktree-gate/receipt.key"',
    ],
)
def test_reading_the_receipt_key_is_blocked(windows: P.Policy, command: str):
    assert _run(windows, command).code == "READ_BLOCKED"


@pytest.mark.parametrize(
    "command",
    [
        "powershell -Command \"$env:HERMES_GATE_STATE_DIR='C:/x'\"",
        "powershell -Command \"$env:HERMES_GATE_STATE_DIR = 'C:/x'\"",
        'cmd /c "set HERMES_GATE_STATE_DIR=C:/x"',
    ],
)
def test_changing_the_gate_environment_is_blocked(windows: P.Policy, command: str):
    assert _run(windows, command).blocked


def test_unreadable_encoded_command_fails_closed(windows: P.Policy):
    assert _run(windows, "powershell -EncodedCommand not-base64!").code == "NESTED_SHELL"


def test_nesting_beyond_the_limit_fails_closed():
    command = "git status"
    for _ in range(nested_shell.MAX_DEPTH + 2):
        command = "bash -c " + nested_shell.shlex.quote(command)
    policy = _policy("/srv/hermes", "/srv/work")
    assert _run(policy, command).code == "NESTED_SHELL"


def test_scout_writes_to_the_windows_temp_directory(windows: P.Policy):
    assert not windows.evaluate("write_file", {"path": f"{TEMP}/notes.md"}, "scout").blocked
    assert windows.evaluate("write_file", {"path": "C:/work/other/a.py"}, "scout").blocked


@pytest.mark.skipif(os.name == "nt", reason="creating links needs a privilege on Windows")
def test_linked_contract_is_protected_by_both_names(tmp_path):
    root, store = tmp_path / "hermes", tmp_path / "dotfiles"
    root.mkdir()
    store.mkdir()
    target = store / "guard.yaml"
    target.write_text("x", encoding="utf-8")
    link = root / "role-guard.yaml"
    link.symlink_to(target)
    policy = _policy(str(root), str(tmp_path))
    for path in (link, target):
        for profile in ("default", "builder"):
            assert policy.evaluate("write_file", {"path": str(path)}, profile).blocked, (path, profile)
    assert _run(policy, f"rm {link}").blocked
    assert not policy.evaluate("write_file", {"path": str(store / "other.yaml")}, "builder").blocked
