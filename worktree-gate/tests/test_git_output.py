"""Git byte output is strict for trusted fields and lossy for diagnostics."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from worktree_gate import cli, harvest, manifest, preverify, worktrees
from worktree_gate.errors import ContractError


def test_unicode_git_output_invalid_overlay_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    overlay = repo / ".hermes" / "presets" / "demo.json"
    overlay.parent.mkdir(parents=True)
    overlay.write_bytes(b'{"presets":{"verify":{"command":"caf\xe9"}}}')
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
        capture_output=True,
    )
    with pytest.raises(ContractError) as exc:
        manifest.load_overlay(repo, "main", "demo")
    assert exc.value.code == "MANIFEST_INVALID"


@pytest.mark.parametrize(
    "probe",
    [
        lambda p: worktrees._worktree_entries(p),
        lambda p: worktrees._git_dir(p, "rev-parse", "HEAD"),
        lambda p: cli._git_field(p, "HEAD"),
        cli._git_dirty,
        lambda p: harvest.resolve_ref(p, "HEAD"),
        lambda p: harvest.resolve_commit(p, "HEAD"),
    ],
)
def test_unicode_git_output_invalid_structured_stdout_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe
) -> None:
    def fake_run(args, **kwargs):
        stdout = b"identity\xe9"
        if kwargs.get("text") or kwargs.get("encoding"):
            stdout = stdout.decode(kwargs.get("encoding", "utf-8"), errors=kwargs.get("errors", "strict"))
        return subprocess.CompletedProcess(args, 0, stdout, b"diagnostic\xe9")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ContractError):
        probe(tmp_path)


@pytest.mark.parametrize("probe", [preverify._git_head, preverify._git_dirty])
def test_unicode_git_output_invalid_preverify_stdout_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe
) -> None:
    def fake_run(args, **kwargs):
        stdout = b"identity\xe9"
        if kwargs.get("text") or kwargs.get("encoding"):
            stdout = stdout.decode(kwargs.get("encoding", "utf-8"), errors=kwargs.get("errors", "strict"))
        return subprocess.CompletedProcess(args, 0, stdout, b"diagnostic\xe9")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(preverify._Unavailable):
        probe(tmp_path)


@pytest.mark.parametrize(
    "command", [("worktree", "prune"), ("worktree", "repair"), ("worktree", "remove"), ("branch", "-D")]
)
def test_unicode_git_output_diagnostic_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    monkeypatch.setattr(
        subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 0, b"out\xe9", b"err\xe9")
    )
    proc = worktrees._git(tmp_path, *command)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "out\ufffd", "err\ufffd")


def test_unicode_git_output_structured_probe_ignores_legacy_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "a" * 40
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, f"{sha}\r\n".encode(), b"warning\xe9"),
    )
    assert cli._git_field(tmp_path, "HEAD") == sha
    assert preverify._git_head(tmp_path) == sha
    assert harvest.resolve_ref(tmp_path, "HEAD") == sha
    assert harvest.resolve_commit(tmp_path, "HEAD") == sha
    assert worktrees._git_dir(tmp_path, "rev-parse", "HEAD").stdout == f"{sha}\n"
    assert worktrees._git(tmp_path, "rev-parse", "HEAD").stderr == "warning\ufffd"


def test_unicode_git_output_harvest_identity_error_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 0, b"bad\xe9", b""))
    with pytest.raises(ContractError) as commit:
        harvest.resolve_commit(tmp_path, "HEAD")
    assert commit.value.code == "ATTESTATION_INVALID"
    with pytest.raises(ContractError) as ref:
        harvest.resolve_ref(tmp_path, "HEAD")
    assert ref.value.code == "REF_UNRESOLVED"
