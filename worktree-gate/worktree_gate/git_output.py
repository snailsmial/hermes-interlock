"""Decode captured Git bytes at the module boundary and invoke Git hermetically."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence

from .errors import ContractError

#: Variables ``git rev-parse --local-env-vars`` reports, plus the parameterized
#: config entries; any of them can redirect ``git -C <repo>`` elsewhere.
GIT_REPOSITORY_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)
_GIT_CONFIG_KEY_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def clean_git_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment without repository-selecting ``GIT_*`` entries."""
    env = os.environ if source is None else source
    return {
        name: value
        for name, value in env.items()
        if name not in GIT_REPOSITORY_ENV and not name.startswith(_GIT_CONFIG_KEY_PREFIXES)
    }


def run_git(args: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run ``git`` with a cleaned environment so ``-C`` and ``--git-dir`` are authoritative."""
    return subprocess.run(["git", *args], capture_output=True, check=False, env=clean_git_env(), timeout=timeout)


def _text(data: bytes, *, errors: str) -> str:
    return data.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")


def decode_output(
    proc: subprocess.CompletedProcess[bytes], *, code: str, diagnostic_stdout: bool = False
) -> subprocess.CompletedProcess[str]:
    """Keep structured stdout strict; diagnostic output must not mask Git's exit code."""
    try:
        stdout = _text(proc.stdout, errors="replace" if diagnostic_stdout else "strict")
    except UnicodeDecodeError as exc:
        raise ContractError(code, "git stdout is not valid UTF-8") from exc
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, _text(proc.stderr, errors="replace"))
