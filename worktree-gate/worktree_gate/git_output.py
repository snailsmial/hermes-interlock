"""Decode captured Git bytes at the module boundary."""

from __future__ import annotations

import subprocess

from .errors import ContractError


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
