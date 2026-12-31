"""Read-only git plumbing shared by the PR gate modules."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .errors import ContractError

SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "USER", "LOGNAME")


def _env() -> dict[str, str]:
    child = {name: os.environ[name] for name in SAFE_ENV if name in os.environ}
    child.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    child["GIT_TERMINAL_PROMPT"] = "0"
    return child


def diagnostic_text(data: bytes | str | None) -> str:
    """Decode diagnostic bytes without creating a failure after a side effect."""
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data or ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def decode_output(
    proc: subprocess.CompletedProcess[bytes], *, diagnostic_stdout: bool = False
) -> subprocess.CompletedProcess[str]:
    """Decode structured stdout strictly; never let diagnostics hide the exit code."""
    try:
        stdout = (
            diagnostic_text(proc.stdout)
            if diagnostic_stdout
            else proc.stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        )
    except UnicodeDecodeError as exc:
        raise ContractError("GIT_FAILED", "git stdout is not valid UTF-8") from exc
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, diagnostic_text(proc.stderr))


def try_run(root: Path, *args: str) -> tuple[int, str]:
    """``(exit code, stdout)`` for a read-only git command; stderr is folded into stdout."""
    code, stdout, stderr = try_run_bytes(root, *args)
    if code != 0:
        return code, stderr
    try:
        text = stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ContractError("GIT_FAILED", "git stdout is not valid UTF-8") from exc
    return 0, text


def try_run_bytes(root: Path, *args: str) -> tuple[int, bytes, str]:
    """``(exit code, raw stdout bytes, stderr text)``; preserves exact blob bytes."""
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=False,
        env=_env(),
    )
    return proc.returncode, proc.stdout, diagnostic_text(proc.stderr).strip()


def run(root: Path, *args: str) -> str:
    """Stdout of a git command, or ``GIT_FAILED`` with the command that failed."""
    code, output = try_run(root, *args)
    if code != 0:
        raise ContractError("GIT_FAILED", f"git {' '.join(args)}: {output}")
    return output
