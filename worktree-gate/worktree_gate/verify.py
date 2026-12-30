"""The host-wide verification queue: one preset, one lock, no orphans.

Why a single lock for every board: two boards building at once is exactly the
memory thrash this queue exists to prevent, so the lock lives on the shared
``state_dir`` (``$HERMES_GATE_STATE_DIR``, default ``<hermes_root>/worktree-gate``)
and is taken by every ``verify`` run regardless of board. A second, per-preset
guard serialises the same preset name even if a caller reaches this module
without the host lock; ``lock_free`` presets skip only that second guard, never
the host lock.

Child environment: the preset process gets ``SAFE_ENV`` (plus the host's
``extra_safe_env`` and the preset's host-only ``env_by_profile`` names) and
``HERMES_EVIDENCE_DIR``. Nothing else is inherited, so an agent's tokens and
cloud credentials never reach a build script. The resolved POSIX shell
(``/bin/sh`` on POSIX, a configured Git for Windows shell on Windows) itself
adds ``PWD``, ``SHLVL`` and ``_`` (the macOS loader adds
``__CF_USER_TEXT_ENCODING``); none of those carries parent environment data.

Timeout: on POSIX the preset runs with ``start_new_session=True`` so it is a
process group leader; the whole group gets ``SIGTERM``, then ``SIGKILL`` after
``grace_seconds``. Once the leader exits, ``SIGKILL`` is always sent to its
process group even if the pipes are already closed, so a background child that
stayed in the group cannot survive a successful run. A child that calls
``setsid()`` leaves the group and cannot be killed; its pipes get one bounded
``grace_seconds`` drain window so it cannot wedge the lock. On Windows the
child is created with ``CREATE_SUSPENDED``, assigned to a Job Object with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``, and only then resumed, so it runs no
code outside the job; closing the job kills the tree. The direct child is
always reaped, and pipes are drained until closed or bounded by the grace
window. Children of ``cleanup_hooks`` are supervised the same way.

Output: stdout and stderr are drained concurrently (``selectors`` on POSIX,
reader threads on Windows), written inside the run's evidence directory and
truncated at ``max_capture_bytes`` per stream (the rest is still read and
dropped, so a chatty preset cannot deadlock on a full pipe). The first attempt
writes ``stdout.log`` / ``stderr.log``; each retry writes its own
``stdout.<n>.log`` / ``stderr.<n>.log`` so no attempt overwrites another, and
:attr:`Result.output_paths` points at the final attempt's logs with
:attr:`Result.attempts` recording how many ran.
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import _platform
from .errors import ContractError
from .manifest import BOARD_SLUG, PRESET_NAME, Preset
from .worktrees import validate_task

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

HOST_LOCK_NAME = "verify.lock"
PRESET_LOCKS_SUBDIR = "locks"
DEFAULT_GRACE_SECONDS = 5.0
DEFAULT_HOOK_TIMEOUT_SECONDS = 60
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
TIMEOUT_EXIT_CODE = 124


@dataclass(frozen=True)
class Result:
    """What one supervised run produced."""

    exit_code: int
    timed_out: bool
    started: float
    ended: float
    output_paths: tuple[Path, Path]
    evidence_dir: Path
    cleanup: tuple[str, ...] = ()
    attempts: int = 1


def host_lock_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / HOST_LOCK_NAME


def preset_lock_path(state_dir: Path | str, preset: str) -> Path:
    if not PRESET_NAME.match(preset or ""):
        raise ContractError("PRESET_UNKNOWN", str(preset))
    return Path(state_dir) / PRESET_LOCKS_SUBDIR / f"{preset}.lock"


@contextmanager
def _flock(path: Path, timeout_seconds: float, what: str):
    """Host-wide exclusive lock with a bounded wait; ``LOCK_TIMEOUT`` when it expires."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        _platform.lock_exclusive(fd, timeout=timeout_seconds, path=path, what=what)
        try:
            _platform.write_lock_owner(fd, f"{os.getpid()} {what}\n")
            yield
        finally:
            _platform.unlock(fd)
    finally:
        os.close(fd)


def _child_env(
    preset: Preset,
    evidence_dir: Path,
    *,
    env: Mapping[str, str] | None,
    extra_safe_env: Sequence[str],
    profile: str,
) -> dict[str, str]:
    source = os.environ if env is None else env
    names = [*SAFE_ENV, *extra_safe_env, *preset.env_by_profile.get(profile, ())]
    child = {name: source[name] for name in names if name in source}
    child["HERMES_EVIDENCE_DIR"] = str(evidence_dir)
    return child


def _supervise(
    command: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
    out_path: Path,
    err_path: Path,
    timeout: float | None,
    grace_seconds: float,
    max_capture_bytes: int,
) -> tuple[int, bool]:
    """Run ``command`` under the host platform's sandbox; return ``(exit_code, timed_out)``."""
    return _platform.supervise(
        command,
        cwd=cwd,
        env=env,
        out_path=out_path,
        err_path=err_path,
        timeout=timeout,
        grace_seconds=grace_seconds,
        max_capture_bytes=max_capture_bytes,
    )


def _validate_run_names(board: str, task: str, preset: str) -> None:
    if not BOARD_SLUG.match(board or ""):
        raise ContractError("MANIFEST_INVALID", f"board_slug {board!r}")
    validate_task(task)
    if not PRESET_NAME.match(preset or ""):
        raise ContractError("PRESET_UNKNOWN", str(preset))


def _evidence_dir(state_dir: Path, board: str, task: str, preset: str, started: float) -> Path:
    _validate_run_names(board, task, preset)
    logs_dir = (Path(state_dir) / "logs").resolve()
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(started))
    run_dir = Path(tempfile.mkdtemp(dir=logs_dir, prefix=f"{board}--{task}--{preset}--{stamp}-{os.getpid()}-"))
    # security: ensure generated run directory remains strictly inside logs_dir
    if run_dir.resolve().parent != logs_dir:
        raise ContractError("TASK_INVALID", repr(task))
    return run_dir


def run_preset(
    preset: Preset,
    *,
    board: str,
    task: str,
    repo_root: Path | str,
    state_dir: Path | str,
    lock_timeout_seconds: float = 600,
    env: Mapping[str, str] | None = None,
    extra_safe_env: Sequence[str] = (),
    profile: str = "",
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    hook_timeout_seconds: float = DEFAULT_HOOK_TIMEOUT_SECONDS,
    max_capture_bytes: int = MAX_CAPTURE_BYTES,
    default_timeout_seconds: float = 0,
) -> Result:
    """Run one preset behind the host-wide lock and return its captured result."""
    _validate_run_names(board, task, preset.name)
    state = Path(state_dir)
    options = {
        "board": board,
        "task": task,
        "repo_root": Path(repo_root),
        "state": state,
        "env": env,
        "extra_safe_env": extra_safe_env,
        "profile": profile,
        "grace_seconds": grace_seconds,
        "hook_timeout_seconds": hook_timeout_seconds,
        "max_capture_bytes": max_capture_bytes,
        "default_timeout_seconds": default_timeout_seconds,
    }
    with _flock(host_lock_path(state), lock_timeout_seconds, f"verify {board}/{task}"):
        if preset.lock_free:
            return _run(preset, **options)
        with _flock(preset_lock_path(state, preset.name), lock_timeout_seconds, f"preset {preset.name}"):
            return _run(preset, **options)


def _run(
    preset: Preset,
    *,
    board: str,
    task: str,
    repo_root: Path,
    state: Path,
    env: Mapping[str, str] | None,
    extra_safe_env: Sequence[str],
    profile: str,
    grace_seconds: float,
    hook_timeout_seconds: float,
    max_capture_bytes: int,
    default_timeout_seconds: float,
) -> Result:
    try:
        repo = repo_root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ContractError("WORKTREE_MISSING", str(repo_root)) from exc
    candidate = repo / preset.workdir if preset.workdir else repo
    try:
        cwd = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ContractError("WORKTREE_MISSING", str(candidate)) from exc
    if not cwd.is_relative_to(repo):
        raise ContractError(
            "MANIFEST_INVALID", f"preset {preset.name!r} workdir escapes repository: {preset.workdir!r}"
        )
    if not cwd.is_dir():
        raise ContractError("WORKTREE_MISSING", str(cwd))
    started = time.time()
    run_dir = _evidence_dir(state, board, task, preset.name, started)
    out_path, err_path = run_dir / "stdout.log", run_dir / "stderr.log"
    child_env = _child_env(preset, run_dir, env=env, extra_safe_env=extra_safe_env, profile=profile)

    attempts = max(1, preset.max_attempts)
    attempts_run = 0
    for index in range(1, attempts + 1):
        attempts_run = index
        suffix = "" if index == 1 else f".{index}"
        out_path, err_path = run_dir / f"stdout{suffix}.log", run_dir / f"stderr{suffix}.log"
        exit_code, timed_out = _supervise(
            preset.command,
            cwd=cwd,
            env=child_env,
            out_path=out_path,
            err_path=err_path,
            timeout=preset.timeout_seconds or default_timeout_seconds or None,
            grace_seconds=grace_seconds,
            max_capture_bytes=max_capture_bytes,
        )
        if exit_code == 0 and not timed_out:
            break

    cleanup: list[str] = []
    for index, hook in enumerate(preset.cleanup_hooks):
        hook_code, hook_timed_out = _supervise(
            hook,
            cwd=cwd,
            env=child_env,
            out_path=run_dir / f"cleanup-{index}-stdout.log",
            err_path=run_dir / f"cleanup-{index}-stderr.log",
            timeout=hook_timeout_seconds,
            grace_seconds=grace_seconds,
            max_capture_bytes=max_capture_bytes,
        )
        if hook_timed_out:
            cleanup.append(f"cleanup_hooks[{index}] killed after {hook_timeout_seconds}s")
        elif hook_code != 0:
            cleanup.append(f"cleanup_hooks[{index}] exited {hook_code}")

    return Result(
        exit_code=exit_code,
        timed_out=timed_out,
        started=started,
        ended=time.time(),
        output_paths=(out_path, err_path),
        evidence_dir=run_dir,
        cleanup=tuple(cleanup),
        attempts=attempts_run,
    )
