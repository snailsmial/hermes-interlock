"""cmd and PowerShell spellings that must not change what the policy sees."""

from __future__ import annotations

import base64
import ntpath
import shlex

import policy as P
import pytest

ROOT = "C:/Users/dev/AppData/Local/hermes"
WORKSPACE = "C:/work/repo/.worktrees/t1"
CONTRACT = f"{ROOT}/role-guard.yaml"
RUNNERS = {"powershell": ["*"], "cmd": ["*"], "npm": ["test"]}
ROLES = {
    "builder": {"profiles": ["builder"], "mode": "rw"},
    "reviewer": {"profiles": ["reviewer"], "mode": "readonly"},
    "runner": {"profiles": ["runner"], "mode": "readonly", "allowed_runners": RUNNERS},
}


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> P.Policy:
    monkeypatch.setattr(P, "_PATH", ntpath)
    config = P.Config.from_mapping({"roles": ROLES, "operator_profiles": ["default"]})
    assert not config.config_errors
    return P.Policy(config, root=ROOT, env={"HERMES_HOME": ROOT, "HERMES_KANBAN_WORKSPACE": WORKSPACE})


def _run(policy: P.Policy, profile: str, shell: str, script: str) -> P.Decision:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    command = {
        "raw": script,
        "cmd": f"cmd /c {shlex.quote(script)}",
        "ps": f"powershell -Command {shlex.quote(script)}",
        "enc": f"powershell -EncodedCommand {encoded}",
    }[shell]
    return policy.evaluate("terminal", {"command": command, "workdir": WORKSPACE}, profile)


@pytest.mark.parametrize(
    ("profile", "shell", "script"),
    [
        ("default", "cmd", f"del/q {CONTRACT}"),
        ("builder", "cmd", f"rd/s/q {ROOT}"),
        ("builder", "cmd", f"copy/y x.yaml {CONTRACT}"),
        ("builder", "cmd", "setx/m HERMES_HOME x"),
        ("builder", "raw", 'cmd /s/c "git push"'),
        ("builder", "raw", 'cmd /d /v:on/c "git push"'),
        ("builder", "enc", "<# note #> git push"),
        ("default", "enc", f"$m = @'\ndon't stop\n'@\nSet-Content {CONTRACT} x"),
        ("builder", "enc", "git `\r\npush"),
        ("builder", "enc", "git status\r\ngit push"),
        ("builder", "cmd", "git ^\r\npush"),
        ("builder", "raw", "eval -- git push"),
        ("builder", "ps", "Start-Process -Verb RunAs git push"),
        ("builder", "ps", "Start-Process bash -ArgumentList '-c \"git push\"'"),
        ("builder", "ps", "return git push"),
        ("builder", "ps", "throw git push"),
        ("builder", "ps", "[string]$r = git push"),
        ("builder", "ps", "$a, $b = git push"),
        ("builder", "cmd", "start /d C:/work git push"),
        ("builder", "cmd", "if exist x @git push"),
        ("builder", "cmd", "for /f %i in (x) do @git push"),
        ("builder", "raw", "powershell \u2013Command 'git push'"),
        ("builder", "ps", "setx HERMES_HOME x"),
        ("builder", "ps", f"xcopy /y x.yaml {CONTRACT}"),
        ("builder", "ps", f"robocopy C:/x {ROOT} role-guard.yaml"),
        ("default", "cmd", f"robocopy C:/x {ROOT} role-guard.yaml"),
        ("builder", "raw", f"robocopy C:/x {ROOT} //mir"),
        ("builder", "raw", "setx HERMES_HOME x"),
        ("builder", "raw", "echo x | xargs git push"),
        ("builder", "raw", "winpty git push"),
    ],
)
def test_spelling_does_not_hide_a_command(policy: P.Policy, profile: str, shell: str, script: str):
    assert _run(policy, profile, shell, script).blocked


@pytest.mark.parametrize(
    ("profile", "shell", "script"),
    [
        ("reviewer", "enc", "<# a -> b #>\ngit status"),
        ("builder", "enc", "git commit -m @'\ndon't do this; git push later\n'@"),
        ("reviewer", "ps", "git log | Tee-Object -Variable x"),
        ("builder", "cmd", "set HERMES_HOME"),
        ("runner", "ps", "Get-ChildItem"),
        ("runner", "ps", "gci"),
        ("runner", "ps", "npm test | Select-Object -First 5"),
        ("runner", "cmd", "dir /b"),
        ("builder", "raw", "find src -name '*.py' | xargs grep push"),
        ("builder", "cmd", "xcopy /e /y src build"),
        ("builder", "ps", "robocopy src build /e"),
    ],
)
def test_harmless_spellings_still_run(policy: P.Policy, profile: str, shell: str, script: str):
    decision = _run(policy, profile, shell, script)
    assert not decision.blocked, decision


def test_runner_still_rejects_what_is_not_listed(policy: P.Policy):
    assert _run(policy, "runner", "ps", "npm publish").code == "RUNNER_DENIED"
    assert _run(policy, "runner", "ps", "Get-ChildItem | Remove-Item").blocked


@pytest.mark.parametrize("args", [{"command": "git", "args": ["push"]}, {"command": ["git", "push"]}])
def test_mcp_shell_arguments_are_joined(policy: P.Policy, args: dict):
    assert policy.evaluate("mcp__box__run_command", args, "builder").blocked


def test_unclosed_here_string_fails_closed(policy: P.Policy):
    assert _run(policy, "builder", "enc", "$m = @'\ngit status").code == "NESTED_SHELL"
