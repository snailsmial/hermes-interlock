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


def try_run(root: Path, *args: str) -> tuple[int, str]:
    """``(exit code, stdout)`` for a read-only git command; stderr is folded into stdout."""
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        check=False,
        env=_env(),
    )
    if proc.returncode != 0:
        return proc.returncode, proc.stderr.strip()
    return 0, proc.stdout


def run(root: Path, *args: str) -> str:
    """Stdout of a git command, or ``GIT_FAILED`` with the command that failed."""
    code, output = try_run(root, *args)
    if code != 0:
        raise ContractError("GIT_FAILED", f"git {' '.join(args)}: {output}")
    return output
