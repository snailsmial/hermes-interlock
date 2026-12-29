"""Merge card branches inside an ephemeral worktree and gate them with one preset.

The real checkout is never merged into: ``git worktree add`` points at a
directory created by ``tempfile.mkdtemp``, every card branch is merged there,
the preset runs there, and the worktree is removed in a ``finally`` block. A
conflicting merge is aborted before removal, so the repository keeps no
``MERGE_HEAD`` and no half-merged index. The source branches are only read.

This module never signs a receipt. A receipt is written by the verification
process (``hermes gate verify``) and nothing else, so a successful integration
run here is not evidence - it is a precondition for collecting one.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import _platform, config, gitcmd
from .errors import ContractError
from .manifest import BoardManifest, Preset

SAFE_ENV: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TERM",
    "SHELL",
    "USER",
    "LOGNAME",
)
DEFAULT_TIMEOUT_SECONDS = 900
TIMEOUT_EXIT_CODE = 124
GRACE_SECONDS = 5.0
MAX_OUTPUT_CHARS = 4000
MAX_CAPTURE_BYTES = 1024 * 1024
TEMP_PREFIX = "hermes-integrate-"

# platform: merge commits get a fixed identity and no repo hook; the committer
# date still varies, so merged_head differs per run.
GIT_CONFIG = (
    "-c",
    "user.name=hermes-integrate",
    "-c",
    "user.email=integrate@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
)


@dataclass(frozen=True)
class MergeResult:
    """What one integration run produced, including whether it cleaned up."""

    merged_head: str
    branches: tuple[str, ...]
    preset: str
    exit_code: int
    timed_out: bool
    error: str = ""
    conflict_paths: tuple[str, ...] = ()
    output: str = ""
    temp_dir: str = ""
    cleaned: bool = True


def _filtered_env(env: Mapping[str, str] | None) -> dict[str, str]:
    source = os.environ if env is None else env
    filtered = {name: source[name] for name in SAFE_ENV if name in source}
    filtered.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return filtered


def _git(root: Path, *args: str, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    source = _filtered_env(env)
    source["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", "-C", str(root), *GIT_CONFIG, *args],
        capture_output=True,
        check=False,
        env=source,
    )

    diagnostic_stdout = args[:1] == ("merge",) or args[:2] in {("worktree", "add"), ("worktree", "remove")}
    return gitcmd.decode_output(proc, diagnostic_stdout=diagnostic_stdout)


def _tail(text: str) -> str:
    trimmed = text.strip()
    return trimmed if len(trimmed) <= MAX_OUTPUT_CHARS else trimmed[-MAX_OUTPUT_CHARS:]


def _conflicts(worktree: Path, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    proc = _git(worktree, "diff", "--name-only", "--diff-filter=U", env=env)
    return tuple(sorted(line for line in proc.stdout.splitlines() if line.strip()))


def _verify(branches: Sequence[str], preset: str, board: BoardManifest, env: Mapping[str, str] | None = None) -> Preset:
    declared = board.presets.get(preset)
    if declared is None:
        raise ContractError("PRESET_UNKNOWN", f"{preset}: {sorted(board.presets)}")
    for branch in branches:
        if not branch:
            raise ContractError("BRANCH_UNKNOWN", "empty branch name")
        probe = _git(board.repo_root, "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}", env=env)
        if probe.returncode != 0:
            raise ContractError("BRANCH_UNKNOWN", branch)
    return declared


def _read_log(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _run_preset(worktree: Path, preset: Preset, env: Mapping[str, str] | None) -> tuple[int, bool, str]:
    child = _filtered_env(env)
    child["HERMES_INTEGRATION"] = "1"
    cwd = worktree / preset.workdir if preset.workdir else worktree
    timeout = preset.timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    with tempfile.TemporaryDirectory(prefix="hermes-integrate-logs-") as logs:
        out_path = Path(logs) / "stdout.log"
        err_path = Path(logs) / "stderr.log"
        exit_code, timed_out = _platform.supervise(
            preset.command,
            cwd=cwd,
            env=child,
            out_path=out_path,
            err_path=err_path,
            timeout=timeout,
            grace_seconds=GRACE_SECONDS,
            max_capture_bytes=MAX_CAPTURE_BYTES,
        )
        output = _read_log(out_path) + _read_log(err_path)
    return exit_code, timed_out, _tail(output)


def _merge_and_verify(
    worktree: Path, branches: Sequence[str], preset: Preset, env: Mapping[str, str] | None
) -> MergeResult:
    merged: list[str] = []
    for branch in branches:
        proc = _git(worktree, "merge", "--no-ff", "--no-edit", "-m", f"Merge card branch {branch}", branch, env=env)
        if proc.returncode != 0:
            conflicts = _conflicts(worktree, env=env)
            _git(worktree, "merge", "--abort", env=env)
            return MergeResult(
                merged_head="",
                branches=tuple(branches),
                preset=preset.name,
                exit_code=1,
                timed_out=False,
                error="MERGE_CONFLICT",
                conflict_paths=conflicts,
                output=_tail(proc.stdout + proc.stderr),
            )
        merged.append(branch)
    head = _git(worktree, "rev-parse", "HEAD", env=env).stdout.strip()
    exit_code, timed_out, output = _run_preset(worktree, preset, env)
    return MergeResult(
        merged_head=head,
        branches=tuple(merged),
        preset=preset.name,
        exit_code=exit_code,
        timed_out=timed_out,
        output=output,
    )


def _remove(parent: Path, worktree: Path, repo_root: Path, env: Mapping[str, str] | None = None) -> None:
    _git(repo_root, "worktree", "remove", "--force", str(worktree), env=env)
    shutil.rmtree(parent, ignore_errors=True)


def integrate(
    board: BoardManifest,
    branches: Sequence[str],
    preset: str,
    *,
    settings: config.Settings | None = None,
    keep: bool = False,
    env: Mapping[str, str] | None = None,
) -> MergeResult:
    """Merge ``branches`` onto ``board.base_ref`` in a temporary worktree, then gate it."""
    settings = settings or config.Settings()
    names = tuple(str(branch) for branch in branches)
    if not names:
        raise ContractError("BRANCH_UNKNOWN", "no card branch given")
    declared = _verify(names, preset, board, env=env)
    if settings.tmp_worktree_root:
        Path(settings.tmp_worktree_root).expanduser().mkdir(parents=True, exist_ok=True)
    parent = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=settings.tmp_worktree_root or None))
    worktree = parent / "worktree"
    try:
        added = _git(board.repo_root, "worktree", "add", "--detach", str(worktree), board.base_ref, env=env)
        if added.returncode != 0:
            raise ContractError("WORKTREE_CREATE_FAILED", _tail(added.stderr))
        outcome = _merge_and_verify(worktree, names, declared, env)
    finally:
        if not keep:
            _remove(parent, worktree, board.repo_root, env=env)
    return replace(outcome, temp_dir=str(parent), cleaned=not keep and not parent.exists())
