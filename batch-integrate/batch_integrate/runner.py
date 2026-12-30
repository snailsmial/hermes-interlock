"""Ephemeral integration worktree: merge card branches, run one preset.

The runner never merges into a caller's branch. It creates a temporary
detached worktree at the board's ``base_ref``, merges the card branches there
in order, and runs the named preset inside it. On cleanup the worktree and its
temporary directory are removed unless ``--keep`` asked to keep them for
inspection.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import _platform, config, gitcmd
from .errors import ContractError
from .manifest import BoardManifest, Preset

DEFAULT_TIMEOUT_SECONDS = 900
DEFAULT_HOOK_TIMEOUT_SECONDS = 60
TIMEOUT_EXIT_CODE = 124
GRACE_SECONDS = 5.0
MAX_OUTPUT_CHARS = 4000
MAX_CAPTURE_BYTES = 1024 * 1024
TEMP_PREFIX = "hermes-integrate-"
HOST_LOCK_NAME = "verify.lock"
PRESET_LOCKS_SUBDIR = "locks"
PRESET_SAFE_ENV: tuple[str, ...] = (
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
MERGE_CONFIG = (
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
class IntegrateResult:
    """Everything one ``integrate run`` invocation observed."""

    exit_code: int
    preset: str
    branches: tuple[str, ...]
    temp_dir: str
    merged_head: str = ""
    timed_out: bool = False
    error: str = ""
    conflict_paths: tuple[str, ...] = ()
    cleaned: bool = True
    output: str = ""
    cleanup: tuple[str, ...] = field(default=())


def _filtered_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Only the safe Git/preset names; tokens and cloud credentials never leak."""
    source = os.environ if env is None else env
    return {name: source[name] for name in gitcmd.SAFE_ENV if name in source}


_STRUCTURED_GIT_COMMANDS = {
    "rev-parse",
    "rev-list",
    "diff",
    "log",
    "ls-tree",
    "ls-remote",
    "status",
    "branch",
    "show-ref",
    "for-each-ref",
}


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run Git with the safe environment; diagnostics are lossy, structured output strict."""
    tokens = list(args)
    while tokens[:1] == ["-c"] or tokens[:3] == list(MERGE_CONFIG[:3]):
        if tokens[:1] == ["-c"] and len(tokens) >= 2:
            tokens = tokens[2:]
        else:
            tokens = tokens[6:]
    structured = bool(tokens) and tokens[0] in _STRUCTURED_GIT_COMMANDS
    env = _filtered_env()
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False, env=env)
    except FileNotFoundError as exc:
        raise ContractError("GIT_FAILED", "git is not installed or not on PATH") from exc
    return gitcmd.decode_output(proc, diagnostic_stdout=not structured)


def _git_run(root: Path, *args: str) -> tuple[int, str]:
    proc = _git(root, *args)
    output = proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)
    return proc.returncode, output.strip()


def _tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


def _read_log(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _command_output(out_path: Path, err_path: Path) -> str:
    parts = [_read_log(out_path), _read_log(err_path)]
    return _tail("".join(part for part in parts if part))


def _child_env(
    preset: Preset,
    *,
    env: Mapping[str, str] | None,
    extra_safe_env: Sequence[str],
    profile: str,
) -> dict[str, str]:
    source = os.environ if env is None else env
    names = [*PRESET_SAFE_ENV, *extra_safe_env, *preset.env_by_profile.get(profile, ())]
    child = {name: source[name] for name in names if name in source}
    child["HERMES_INTEGRATION"] = "1"
    if profile:
        child["HERMES_PROFILE"] = profile
    return child


@contextmanager
def _flock(path: Path, timeout_seconds: float, what: str):
    """Host-wide exclusive lock with a bounded wait; ``LOCK_TIMEOUT`` when it expires."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise ContractError("LOCK_TIMEOUT", f"cannot open lock {path}: {exc}") from exc
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
        _platform.lock_exclusive(fd, timeout=timeout_seconds, path=path)
        try:
            _platform.write_lock_owner(fd, f"{os.getpid()} {what}\n")
            yield
        finally:
            try:
                _platform.unlock(fd)
            except OSError:
                pass
    finally:
        os.close(fd)


def _host_lock_path(settings: config.Settings) -> Path:
    return Path(settings.state_dir) / HOST_LOCK_NAME


def _preset_lock_path(settings: config.Settings, preset: str) -> Path:
    return Path(settings.state_dir) / PRESET_LOCKS_SUBDIR / f"{preset}.lock"


def _resolve_branches(board: BoardManifest, branches: Sequence[str]) -> None:
    for branch in branches:
        code, _ = gitcmd.try_run(board.repo_root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
        if code != 0:
            raise ContractError("BRANCH_UNKNOWN", f"branch {branch!r} does not resolve to a commit")


def _merge(worktree: Path, board: BoardManifest, branches: Sequence[str]) -> tuple[bool, tuple[str, ...], str, str]:
    """Merge branches into the detached worktree; return (ok, conflicts, error, git output)."""
    for branch in branches:
        code, output = _git_run(worktree, *MERGE_CONFIG, "merge", "--no-ff", "--no-edit", f"refs/heads/{branch}")
        if code == 0:
            continue
        paths_code, listing = gitcmd.try_run(worktree, "diff", "--name-only", "--diff-filter=U", "-z")
        conflicts = tuple(path for path in listing.split("\0") if path) if paths_code == 0 else ()
        _git_run(worktree, *MERGE_CONFIG, "merge", "--abort")
        if conflicts:
            return False, conflicts, "MERGE_CONFLICT", _tail(output)
        return False, (), "MERGE_FAILED", _tail(output)
    return True, (), "", ""


def _run_preset(
    worktree: Path,
    preset: Preset,
    *,
    temp_dir: Path,
    settings: config.Settings,
    env: Mapping[str, str] | None,
    profile: str,
) -> tuple[int, bool, str, tuple[str, ...]]:
    cwd = worktree / preset.workdir if preset.workdir else worktree
    try:
        resolved = cwd.resolve()
        root = worktree.resolve()
        inside = resolved == root or root in resolved.parents
    except OSError:
        inside = False
    if not inside or not cwd.is_dir():
        raise ContractError(
            "WORKDIR_MISSING",
            f"preset {preset.name!r} workdir {preset.workdir!r} does not exist in the integration worktree",
        )

    child_env = _child_env(preset, env=env, extra_safe_env=settings.extra_safe_env, profile=profile)
    timeout = preset.timeout_seconds or settings.cmd_timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    out_path, err_path = temp_dir / "preset.out", temp_dir / "preset.err"
    attempts = max(1, preset.max_attempts)
    exit_code = 0
    timed_out = False
    for attempt in range(attempts):
        exit_code, timed_out = _platform.supervise(
            preset.command,
            cwd=cwd,
            env=child_env,
            out_path=out_path,
            err_path=err_path,
            timeout=timeout,
            grace_seconds=GRACE_SECONDS,
            max_capture_bytes=MAX_CAPTURE_BYTES,
        )
        if exit_code == 0 or timed_out or attempt + 1 == attempts:
            break

    cleanup: list[str] = []
    for index, hook in enumerate(preset.cleanup_hooks):
        hook_code, hook_timed_out = _platform.supervise(
            hook,
            cwd=cwd,
            env=child_env,
            out_path=temp_dir / f"cleanup-{index}.out",
            err_path=temp_dir / f"cleanup-{index}.err",
            timeout=DEFAULT_HOOK_TIMEOUT_SECONDS,
            grace_seconds=GRACE_SECONDS,
            max_capture_bytes=MAX_CAPTURE_BYTES,
        )
        if hook_timed_out:
            cleanup.append(f"cleanup_hooks[{index}] killed after {DEFAULT_HOOK_TIMEOUT_SECONDS}s")
        elif hook_code != 0:
            cleanup.append(f"cleanup_hooks[{index}] exited {hook_code}")
    return exit_code, timed_out, _command_output(out_path, err_path), tuple(cleanup)


def integrate(
    board: BoardManifest,
    branches: Sequence[str],
    preset_name: str,
    *,
    settings: config.Settings | None = None,
    env: Mapping[str, str] | None = None,
    keep: bool = False,
) -> IntegrateResult:
    """Merge ``branches`` in an ephemeral worktree and run the named preset there."""
    settings = settings or config.Settings()
    preset = board.presets.get(preset_name)
    if preset is None:
        raise ContractError("PRESET_UNKNOWN", preset_name)
    _resolve_branches(board, branches)
    source_env = os.environ if env is None else env
    profile = (source_env.get("HERMES_PROFILE") or "").strip()
    if preset.env_by_profile and not profile:
        raise ContractError(
            "PROFILE_REQUIRED",
            f"preset {preset.name!r} declares env_by_profile; set HERMES_PROFILE to a profile it names",
        )
    base_code, base_output = gitcmd.try_run(board.repo_root, "rev-parse", "--verify", f"{board.base_ref}^{{commit}}")
    if base_code != 0:
        raise ContractError("GIT_FAILED", f"base_ref {board.base_ref}: {base_output.strip()}")

    tmp_root = (
        Path(settings.tmp_worktree_root).expanduser() if settings.tmp_worktree_root else Path(tempfile.gettempdir())
    )
    try:
        tmp_root.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=tmp_root))
    except OSError as exc:
        raise ContractError("TMP_ROOT_INVALID", f"{tmp_root}: {exc}") from exc
    worktree = temp_dir / "worktree"
    merged_head = ""
    result: IntegrateResult | None = None
    cleaned = False
    try:
        code, output = _git_run(board.repo_root, "worktree", "add", "--detach", str(worktree), base_output.strip())
        if code != 0:
            raise ContractError("WORKTREE_CREATE_FAILED", output.strip())

        lock_timeout = float(settings.lock_timeout_seconds)

        def body() -> IntegrateResult:
            nonlocal merged_head
            ok, conflicts, error, merge_output = _merge(worktree, board, branches)
            if not ok:
                return IntegrateResult(
                    exit_code=1,
                    preset=preset.name,
                    branches=tuple(branches),
                    temp_dir=str(temp_dir),
                    error=error,
                    conflict_paths=conflicts,
                    output=merge_output,
                )
            merged_head = gitcmd.run(worktree, "rev-parse", "HEAD").strip()
            exit_code, timed_out, output_text, cleanup = _run_preset(
                worktree,
                preset,
                temp_dir=temp_dir,
                settings=settings,
                env=env,
                profile=profile,
            )
            return IntegrateResult(
                exit_code=TIMEOUT_EXIT_CODE if timed_out else exit_code,
                preset=preset.name,
                branches=tuple(branches),
                temp_dir=str(temp_dir),
                merged_head=merged_head,
                timed_out=timed_out,
                output=output_text,
                cleanup=cleanup,
            )

        with _flock(_host_lock_path(settings), lock_timeout, f"integrate {preset.name}"):
            if preset.lock_free:
                result = body()
            else:
                with _flock(
                    _preset_lock_path(settings, preset.name),
                    lock_timeout,
                    f"preset {preset.name}",
                ):
                    result = body()
    finally:
        kept = bool(keep and result is not None)
        if not kept:
            _git_run(board.repo_root, "worktree", "remove", "--force", str(worktree))
            _git_run(board.repo_root, "worktree", "prune")
            shutil.rmtree(temp_dir, ignore_errors=True)
            cleaned = True
        else:
            cleaned = False
    assert result is not None
    if cleaned != result.cleaned:
        result = IntegrateResult(
            exit_code=result.exit_code,
            preset=result.preset,
            branches=result.branches,
            temp_dir=result.temp_dir,
            merged_head=result.merged_head,
            timed_out=result.timed_out,
            error=result.error,
            conflict_paths=result.conflict_paths,
            cleaned=cleaned,
            output=result.output,
            cleanup=result.cleanup,
        )
    return result
