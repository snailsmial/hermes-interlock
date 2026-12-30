"""Git diagnostics may be lossy but structured data must fail closed."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from batch_integrate import gitcmd, runner
from batch_integrate.errors import ContractError


def test_unicode_git_output_invalid_diagnostics_are_lossy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args, **kwargs):
        stdout, stderr = b"head\r\n", b"warn\xe9\r\n"
        if kwargs.get("text") or kwargs.get("encoding"):
            stdout = stdout.decode(kwargs.get("encoding", "utf-8"), errors=kwargs.get("errors", "strict"))
            stderr = stderr.decode(kwargs.get("encoding", "utf-8"), errors=kwargs.get("errors", "strict"))
        return subprocess.CompletedProcess(args, 0, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert gitcmd.run(tmp_path, "rev-parse", "HEAD") == "head\n"
    assert runner._git(tmp_path, "rev-parse", "HEAD").stdout == "head\n"


@pytest.mark.parametrize("command", [("worktree", "add"), ("worktree", "remove"), ("merge", "--no-ff")])
def test_unicode_git_output_runner_diagnostic_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    def fake_run(args, **kwargs):
        stdout = b"output\xe9"
        if kwargs.get("text") or kwargs.get("encoding"):
            stdout = stdout.decode(kwargs.get("encoding", "utf-8"), errors=kwargs.get("errors", "strict"))
        return subprocess.CompletedProcess(args, 0, stdout, b"warning\xe9")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert runner._git(tmp_path, *command).stdout == "output\ufffd"


@pytest.mark.parametrize("probe", [gitcmd.run, runner._git])
def test_unicode_git_output_invalid_structured_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe) -> None:
    def fake_run(args, **kwargs):
        stdout = b"identity\xe9"
        if kwargs.get("text") or kwargs.get("encoding"):
            stdout = stdout.decode(kwargs.get("encoding", "utf-8"), errors=kwargs.get("errors", "strict"))
        return subprocess.CompletedProcess(args, 0, stdout, b"warning\xe9")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ContractError) as exc:
        probe(tmp_path, "rev-parse", "HEAD")
    assert exc.value.code == "GIT_FAILED"


def test_unicode_git_output_failed_readonly_command_retains_exit_and_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 128, b"ignored\xe9", b"error\xe9\r\n"),
    )
    assert gitcmd.try_run(tmp_path, "rev-parse", "HEAD") == (128, "error\ufffd")
    with pytest.raises(ContractError) as exc:
        gitcmd.run(tmp_path, "rev-parse", "HEAD")
    assert exc.value.code == "GIT_FAILED"
    assert "error\ufffd" in exc.value.detail
