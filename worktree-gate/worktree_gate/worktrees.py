"""Materialize and repair task worktrees from the board manifest.

``prepare`` is the only place that creates a task worktree, so a host without
shell hooks still gets one: when no manifest exists the Python defaults
(``.worktrees``, ``wt/``, ``HEAD``) are used. ``heal`` re-attaches a missing
worktree and re-registers a stale one, but refuses to touch a worktree that
carries commits beyond the base ref.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import _platform
from .errors import ContractError
from .git_output import decode_output, run_git
from .manifest import TASK_ID


@dataclass(frozen=True)
class Layout:
    """Where a task worktree lives and which commit it starts from."""

    repo_root: Path
    worktree_dir: str = ".worktrees"
    branch_prefix: str = "wt/"
    base_ref: str = "HEAD"
    lock_dir: Path | None = None

    def path_for(self, task: str) -> Path:
        return (self.repo_root / self.worktree_dir).resolve() / task

    def branch_for(self, task: str) -> str:
        return f"{self.branch_prefix}{task}"


@dataclass(frozen=True)
class Outcome:
    """What a command did: ``created``, ``reattached``, ``unchanged``, ``healthy`` or ``dirty``."""

    path: Path
    branch: str
    action: str


def _oneline(text: str) -> str:
    return " ".join(str(text).split()) or "no output"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = run_git(["-C", str(repo), *args])
    diagnostic_stdout = args[:2] in {
        ("worktree", "add"),
        ("worktree", "remove"),
        ("worktree", "prune"),
        ("worktree", "repair"),
        ("branch", "-D"),
    }
    return decode_output(proc, code="WORKTREE_INTERRUPTED", diagnostic_stdout=diagnostic_stdout)


def _git_dir(git_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = run_git(["--git-dir", str(git_dir), *args])
    return decode_output(proc, code="WORKTREE_INTERRUPTED")


def _fail(code: str, what: str, proc: subprocess.CompletedProcess) -> ContractError:
    raw = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
    return ContractError(code, f"{what}: {_oneline(raw)}")


def validate_task(task: str) -> None:
    """Refuse task ids that are not safe worktree or filename segments."""
    if not TASK_ID.match(task or ""):
        raise ContractError("TASK_INVALID", repr(task))


_validate_task = validate_task


def _branch_ref(branch: str) -> str:
    return f"refs/heads/{branch}"


def _describe(branch_ref: str) -> str:
    return branch_ref or "a detached HEAD"


def discover_repo_root(start: Path | None = None) -> Path:
    """The primary git work tree enclosing ``start``, never a linked worktree."""
    base = (start or Path.cwd()).resolve()
    top = _git(base, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        raise ContractError("MANIFEST_INVALID", "no repo: pass --repo or run inside a git work tree")
    common = _git(base, "rev-parse", "--git-common-dir")
    raw = common.stdout.strip()
    if common.returncode == 0 and raw:
        common_dir = Path(raw) if Path(raw).is_absolute() else (base / raw)
        common_dir = common_dir.resolve()
        if common_dir.name == ".git":
            return common_dir.parent
    return Path(top.stdout.strip()).resolve()


def _ensure_repo(layout: Layout) -> None:
    if not layout.repo_root.is_dir():
        raise ContractError("MANIFEST_INVALID", f"repo_root {layout.repo_root} is not a directory")
    proc = _git(layout.repo_root, "rev-parse", "--is-inside-work-tree")
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise ContractError("MANIFEST_INVALID", f"{layout.repo_root} is not a git work tree")


def _worktree_entries(repo: Path) -> dict[Path, str]:
    """Map every registered worktree path to its branch ref (``""`` when detached)."""
    proc = _git(repo, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        raise _fail("WORKTREE_INTERRUPTED", "git worktree list", proc)
    entries: dict[Path, str] = {}
    current: Path | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree ") :]).resolve()
            entries[current] = ""
        elif line.startswith("branch ") and current is not None:
            entries[current] = line[len("branch ") :]
        elif not line.strip():
            current = None
    return entries


@contextlib.contextmanager
def _task_lock(layout: Layout, task: str) -> Iterator[None]:
    """Serialise prepare/heal for one task so a loser never cleans up the winner's worktree."""
    directory = layout.lock_dir or (_common_git_dir(layout.repo_root) / "interlock-locks")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"task-{task}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
    try:
        _platform.lock_exclusive(fd, timeout=None, path=path, what=f"worktree task {task}")
        yield
    finally:
        try:
            _platform.unlock(fd)
        finally:
            os.close(fd)


def _prune(repo: Path) -> None:
    proc = _git(repo, "worktree", "prune")
    if proc.returncode != 0:
        raise _fail("WORKTREE_INTERRUPTED", "git worktree prune", proc)


def _resolve_base(layout: Layout) -> str:
    proc = _git(layout.repo_root, "rev-parse", "--verify", "--quiet", f"{layout.base_ref}^{{commit}}")
    commit = proc.stdout.strip()
    if proc.returncode != 0 or not commit:
        raise ContractError("MANIFEST_INVALID", f"base ref {layout.base_ref} does not resolve to a commit")
    return commit


def _branch_commit(repo: Path, branch: str) -> str | None:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", _branch_ref(branch))
    return proc.stdout.strip() or None


def _ahead_count(repo: Path, base: str, rev: str) -> int:
    proc = _git(repo, "rev-list", "--count", f"{base}..{rev}")
    if proc.returncode != 0:
        raise _fail("WORKTREE_INTERRUPTED", f"git rev-list {base}..{rev}", proc)
    return int(proc.stdout.strip() or 0)


def repo_is_dirty(repo: Path, *, ignored: bool = False, timeout: float | None = None) -> bool:
    """Whether the worktree has uncommitted work, visible or hidden from a default ``git status``.

    Explicit flags override ``status.showUntrackedFiles`` and submodule
    configuration, and hidden index flags (skip-worktree/assume-unchanged) are
    refused even when ``status`` reports a clean tree. ``--repo`` may name a
    subdirectory, so the index scan uses the ``:/`` pathspec to cover the whole
    repository.
    """
    args = ["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"]
    if ignored:
        args.append("--ignored")
    proc = run_git(["-C", str(repo), *args], timeout=timeout)
    status = decode_output(proc, code="WORKTREE_INTERRUPTED")
    if status.returncode != 0:
        raise _fail("WORKTREE_INTERRUPTED", f"git status in {repo}", status)
    if status.stdout.strip():
        return True
    proc = run_git(["-C", str(repo), "ls-files", "-v", "-z", "--", ":/"], timeout=timeout)
    flags = decode_output(proc, code="WORKTREE_INTERRUPTED")
    if flags.returncode != 0:
        raise _fail("WORKTREE_INTERRUPTED", f"git ls-files in {repo}", flags)
    for entry in flags.stdout.split("\0"):
        if not entry:
            continue
        tag = entry[0]
        if tag == "S" or tag.islower():
            return True
    return False


def _is_dirty(repo: Path, *, ignored: bool = False) -> bool:
    return repo_is_dirty(repo, ignored=ignored)


def _owner(entries: dict[Path, str], branch: str) -> Path | None:
    return next((path for path, ref in entries.items() if ref == _branch_ref(branch)), None)


def _common_git_dir(repo: Path) -> Path:
    proc = _git(repo, "rev-parse", "--git-common-dir")
    raw = proc.stdout.strip()
    if proc.returncode != 0 or not raw:
        raise _fail("WORKTREE_INTERRUPTED", "git rev-parse --git-common-dir", proc)
    path = Path(raw)
    return (path if path.is_absolute() else repo / path).resolve()


def _unregistered_admin_dir(repo: Path, path: Path) -> Path | None:
    """Locate this repo's ``.git/worktrees/<id>`` dir for an unregistered checkout, if any."""
    git_file = path / ".git"
    if path.is_symlink() or not path.is_dir() or git_file.is_symlink() or not git_file.is_file():
        return None
    try:
        content = git_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    line = next((row.strip() for row in content.splitlines() if row.strip().startswith("gitdir:")), "")
    if not line:
        return None
    raw_target = line.split(":", 1)[1].strip()
    if not raw_target:
        return None
    target = (Path(raw_target) if Path(raw_target).is_absolute() else path / raw_target).resolve()
    worktrees_dir = _common_git_dir(repo) / "worktrees"
    candidate: Path | None = None
    if target.parent == worktrees_dir and target.is_dir():
        candidate = target
    elif target.parent.name == "worktrees":
        maybe = worktrees_dir / target.name
        if maybe.is_dir():
            candidate = maybe
    if candidate is None:
        return None
    gitdir_file = candidate / "gitdir"
    recorded = gitdir_file.read_text(encoding="utf-8", errors="replace").strip() if gitdir_file.is_file() else ""
    if recorded and Path(recorded).exists() and Path(recorded).resolve() != git_file.resolve():
        return None
    return candidate


def _worktree_head(git_dir: Path) -> tuple[str, str]:
    """Read ``(branch_ref, head_sha)`` from a worktree admin dir without mutating registration."""
    sym = _git_dir(git_dir, "rev-parse", "--symbolic-full-name", "HEAD")
    if sym.returncode != 0:
        raise _fail("WORKTREE_INTERRUPTED", f"git rev-parse HEAD in {git_dir}", sym)
    raw_ref = sym.stdout.strip()
    branch_ref = "" if raw_ref == "HEAD" else raw_ref
    head = _git_dir(git_dir, "rev-parse", "HEAD")
    if head.returncode != 0 or not head.stdout.strip():
        raise _fail("WORKTREE_INTERRUPTED", f"git rev-parse HEAD in {git_dir}", head)
    return branch_ref, head.stdout.strip()


def _discard_partial(repo: Path, path: Path, *, created_branch: str | None = None) -> None:
    """Undo a half-finished ``git worktree add``; only ever called for state we created."""
    _git(repo, "worktree", "remove", "--force", str(path))
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)
    _git(repo, "worktree", "prune")
    if created_branch is not None:
        _git(repo, "branch", "-D", created_branch)


def _add(layout: Layout, path: Path, opts: list[str], start: str | None, action: str, branch: str) -> Outcome:
    existed = path.exists() or path.is_symlink()
    created_branch = branch if "-b" in opts and _branch_commit(layout.repo_root, branch) is None else None
    tail = [str(path)] + ([start] if start is not None else [])
    proc = _git(layout.repo_root, "worktree", "add", *opts, *tail)
    if proc.returncode == 0:
        return Outcome(path, branch, action)
    if not existed:
        _discard_partial(layout.repo_root, path, created_branch=created_branch)
    raise _fail("WORKTREE_CREATE_FAILED", f"git worktree add {path}", proc)


def _reject_if_diverged(layout: Layout, rev: str, target: str) -> None:
    ahead = _ahead_count(layout.repo_root, _resolve_base(layout), rev)
    if ahead:
        raise ContractError(
            "WORKTREE_DIVERGED",
            f"{target} has {ahead} commit(s) not in {layout.base_ref}; refusing to repair it",
        )


def _materialize_missing(layout: Layout, path: Path, branch: str, *, refuse_diverged: bool = False) -> Outcome:
    _prune(layout.repo_root)
    owner = _owner(_worktree_entries(layout.repo_root), branch)
    if owner is not None:
        raise ContractError("WORKTREE_INTERRUPTED", f"branch {branch} is already checked out at {owner}")
    if _branch_commit(layout.repo_root, branch) is not None:
        if refuse_diverged:
            _reject_if_diverged(layout, _branch_ref(branch), f"branch {branch}")
        return _add(layout, path, [], branch, "reattached", branch)
    return _add(layout, path, ["-b", branch], _resolve_base(layout), "created", branch)


def _require_registered_checkout(path: Path, entry: str, branch: str) -> None:
    if entry != _branch_ref(branch):
        raise ContractError("WORKTREE_INTERRUPTED", f"{path} is on {_describe(entry)}, expected {branch}")
    if path.is_symlink() or not path.is_dir() or not (path / ".git").exists():
        raise ContractError("WORKTREE_INTERRUPTED", f"{path} is registered but missing its .git link")


def prepare(task: str, layout: Layout) -> Outcome:
    """Create the task worktree once; later runs report it unchanged."""
    _validate_task(task)
    path = layout.path_for(task)
    branch = layout.branch_for(task)
    _ensure_repo(layout)
    with _task_lock(layout, task):
        entry = _worktree_entries(layout.repo_root).get(path)
        if path.exists() or path.is_symlink():
            if entry is None:
                raise ContractError("WORKTREE_INTERRUPTED", f"{path} exists and is not a registered worktree")
            _require_registered_checkout(path, entry, branch)
            return Outcome(path, branch, "unchanged")
        return _materialize_missing(layout, path, branch)


def heal(task: str, layout: Layout) -> Outcome:
    """Recreate a missing worktree or re-register a stale one, never discarding work."""
    _validate_task(task)
    path = layout.path_for(task)
    branch = layout.branch_for(task)
    _ensure_repo(layout)
    with _task_lock(layout, task):
        entry = _worktree_entries(layout.repo_root).get(path)
        if path.exists() or path.is_symlink():
            if entry is None:
                admin_dir = _unregistered_admin_dir(layout.repo_root, path)
                if admin_dir is None:
                    raise ContractError("WORKTREE_INTERRUPTED", f"{path} exists and is not a registered worktree")
                ref, head_sha = _worktree_head(admin_dir)
                if ref != _branch_ref(branch):
                    raise ContractError("WORKTREE_INTERRUPTED", f"{path} is on {_describe(ref)}, expected {branch}")
                _reject_if_diverged(layout, head_sha, str(path))
                proc = _git(layout.repo_root, "worktree", "repair", str(path))
                entry = _worktree_entries(layout.repo_root).get(path)
                if proc.returncode != 0 or entry != _branch_ref(branch):
                    raise ContractError("WORKTREE_INTERRUPTED", f"{path} exists and could not be re-registered")
            else:
                _require_registered_checkout(path, entry, branch)
                _reject_if_diverged(layout, _branch_ref(branch), str(path))
            return Outcome(path, branch, "dirty" if _is_dirty(path) else "healthy")
        return _materialize_missing(layout, path, branch, refuse_diverged=True)
