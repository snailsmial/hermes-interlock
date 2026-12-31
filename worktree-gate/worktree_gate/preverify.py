"""The ``pre_verify`` receipt gate: ask for the preset a turn forgot to run.

What it does. After a turn edited files, the host fires ``pre_verify`` once and
takes the first non-empty message as one more instruction to the agent. This
hook answers only one question: *is there a signed receipt for the commit this
turn produced, for every preset the board declares?* When one is missing or
stale it returns ``{"action": "continue", "message": ...}`` naming the preset
and the exact ``hermes gate verify`` command that produces it, so "done" costs
one nudge instead of a review round trip. When the receipt set is complete it
stays silent, which is the only thing the host can be trusted to interpret as
"nothing to add".

What it does not do. It is not a sandbox and not an enforcement boundary: it
emits at most **one advisory directive per turn**, the host only fires it when
the turn edited files, and only while ``attempt < agent.max_verify_nudges``
(default 3). A model that ignores the nudge is not stopped by it - ``collect``,
``review-run`` and ``approve-merge`` are what refuse a merge without receipts.
The hook never signs anything, never runs a preset, and never writes board
state.

Failure posture:

* no changed paths, or ``coding`` false - silent, before touching the disk.
* missing or stale receipt - the continue message (``receipt-missing`` /
  ``receipt-stale``).
* uncommitted edits in the worktree (tracked or untracked) - the continue
  message (``worktree-uncommitted``) asking for a commit and every preset: a
  receipt signs a commit, so one at HEAD says nothing about edits not in HEAD.
* a receipt whose own HMAC does not verify (``RECEIPT_INVALID``) - fail closed
  with a blocking directive (``receipt-tampered``), because a forged or
  corrupted receipt must not be mistaken for evidence. A receipt signed by a
  foreign key or in the legacy shape is treated as *absent*, not as tampering:
  refusing to work over a file we cannot read would wedge every turn.
* board database, manifest, evidence directory or key unreadable - one warning
  in the shadow log and no directive. A broken gate must not wedge every turn.
* shared ``worktree-gate.yaml`` invalid - for a coding turn with changed paths
  inside a board task, a ``continue`` directive naming the file and
  ``CONFIG_INVALID`` (the gate fails closed while it cannot read its config);
  outside a board task, silent with a ``context-unavailable`` shadow line.

Shadow first. ``enforce`` defaults to ``false``: the hook appends the decision
it *would* have returned to ``<state_dir>/pre-verify-shadow.log`` (exactly one
line per turn, never a directive), so false positives can be measured across
real cards before a nudge is allowed to reach a worker. Only ``enforce: true``
in the plugin config (or ``enforce`` in the shared ``worktree-gate.yaml``)
returns a message; the shared value is re-read every turn, so fixing the file
takes effect without a restart. When the shared config is unreadable, a host
``enforce`` override still wins; otherwise enforcement is treated as true for
that turn so the ``CONFIG_INVALID`` directive reaches the worker.

The gate reads only the payload keys the host sends - ``session_id``,
``platform``, ``model``, ``coding``, ``attempt``, ``final_response``,
``changed_paths`` - and stays O(1) in the letter of the code: one primary-key
lookup in the board database, one ``git rev-parse HEAD``, one
``git status --porcelain``, and a single name
prefix filter (``<board>--<task>--``) over each evidence directory instead of a
scan of every receipt this host has ever written.
"""

from __future__ import annotations

import json
import logging
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, evidence, manifest
from .errors import ContractError
from .git_output import decode_output, run_git
from .worktrees import repo_is_dirty, validate_task

LOGGER = logging.getLogger("worktree_gate.preverify")
#: Settings this module reads from the host's plugin config (``ctx.get_config``).
HOST_CONFIG_KEYS = ("enforce",)

#: Exactly the keys the host passes to a ``pre_verify`` hook.
PAYLOAD_KEYS = (
    "session_id",
    "platform",
    "model",
    "coding",
    "attempt",
    "final_response",
    "changed_paths",
)

SHADOW_LOG_NAME = "pre-verify-shadow.log"
BOARD_SUBDIR = ("kanban", "boards")
TASK_DB_NAME = "kanban.db"
MANIFEST_NAME = "orchestration.json"
GIT_TIMEOUT_SECONDS = 5.0
DB_TIMEOUT_SECONDS = 1.0

# Decision codes: stable, machine-readable, and what the shadow log records.
PRESENT = "receipt-present"
MISSING = "receipt-missing"
STALE = "receipt-stale"
TAMPERED = "receipt-tampered"
UNCOMMITTED = "worktree-uncommitted"
NO_CHANGES = "no-changes"
NOT_CODING = "not-coding"
CONTEXT_UNAVAILABLE = "context-unavailable"
EVIDENCE_UNREADABLE = "evidence-unreadable"
CONFIG_INVALID = "config-invalid"


@dataclass(frozen=True)
class GateConfig:
    """Host plugin override for enforcement, or None to follow the shared config per turn."""

    enforce: bool | None = None


@dataclass(frozen=True)
class Decision:
    """What the gate concludes about one turn, and why."""

    code: str
    action: str = ""
    message: str = ""
    note: str = ""
    board: str = ""
    task: str = ""
    commit: str = ""
    changed: int = 0
    missing: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()

    @property
    def would(self) -> str | None:
        return self.action or None

    def directive(self) -> dict[str, str]:
        if self.action == "block":
            return {"decision": "block", "reason": self.message}
        return {"action": "continue", "message": self.message}


@dataclass(frozen=True)
class Context:
    """Everything the decision needs, resolved once per turn."""

    board: str
    task: str
    repo: Path
    commit: str
    tree: str
    manifest_digest: str
    required: tuple[str, ...]
    root: Path
    state_dir: Path
    dirty: bool = False


class _Unavailable(Exception):
    """Context could not be resolved; the turn is not gated and the reason is logged."""


class _ConfigInvalid(Exception):
    """The shared ``worktree-gate.yaml`` is unreadable or malformed."""


_CONFIG = GateConfig()


def register_hook(ctx: Any) -> None:
    """Register the gate on ``pre_verify``; safe on a host without hooks."""
    global _CONFIG
    _CONFIG = GateConfig(enforce=_resolve_enforce(ctx))
    register = getattr(ctx, "register_hook", None)
    if register is None:  # pragma: no cover - host without hooks
        return
    register("pre_verify", on_pre_verify)


def on_pre_verify(
    *,
    session_id: str = "",
    platform: str = "",
    model: str = "",
    coding: bool = False,
    attempt: int = 0,
    final_response: str = "",  # noqa: ARG001 - part of the host payload, deliberately unused
    changed_paths: Sequence[str] | None = None,
    **_ignored: Any,
) -> dict[str, str] | None:
    """One directive per turn, shadow-logged, and only enforced when configured."""
    paths = [str(item) for item in (changed_paths or ()) if str(item)]
    try:
        decision = decide(coding=bool(coding), changed=paths)
    except Exception as exc:  # pragma: no cover - the hook must never raise
        LOGGER.warning("worktree-gate pre_verify failed: %s", exc)
        return None
    enforced = _enforce_now()
    try:
        _append_shadow(
            {
                "ts": round(time.time(), 3),
                "session_id": session_id,
                "platform": platform,
                "model": model,
                "coding": bool(coding),
                "attempt": int(attempt),
                "changed": decision.changed,
                "board": decision.board,
                "task": decision.task,
                "commit": decision.commit,
                "code": decision.code,
                "missing": list(decision.missing),
                "stale": list(decision.stale),
                "would": decision.would,
                "enforce": enforced,
                "note": decision.note,
            }
        )
    except Exception as exc:  # pragma: no cover - logging is best effort
        LOGGER.warning("worktree-gate pre_verify shadow log failed: %s", exc)
    if not enforced or decision.action == "":
        return None
    return decision.directive()


def decide(*, coding: bool, changed: Sequence[str], env: Mapping[str, str] | None = None) -> Decision:
    """Resolve context, read this task's receipts, and return the decision."""
    if not changed:
        return Decision(code=NO_CHANGES, note="no changed paths: the host only gates file edits")
    if not coding:
        return Decision(code=NOT_CODING, note="coding posture is false for this platform")
    try:
        context = _context(env)
    except _ConfigInvalid as exc:
        return _config_invalid_decision(str(exc), len(changed), env)
    except _Unavailable as exc:
        return Decision(code=CONTEXT_UNAVAILABLE, note=str(exc), changed=len(changed))
    try:
        passed, stale, tampered = _read_receipts(context, env)
    except _Unavailable as exc:
        return Decision(
            code=EVIDENCE_UNREADABLE,
            note=str(exc),
            changed=len(changed),
            board=context.board,
            task=context.task,
            commit=context.commit,
        )
    base = {
        "changed": len(changed),
        "board": context.board,
        "task": context.task,
        "commit": context.commit,
    }
    if tampered:
        where, code = tampered[0]
        retry = _verify_command(context, context.required[0]) if context.required else "hermes gate verify <preset>"
        return Decision(
            code=TAMPERED,
            action="block",
            message=(
                f"worktree-gate: receipt {where.name} for {context.board}/{context.task} does not verify "
                f"({code}); refusing to treat this turn as verified. Re-run `{retry}` and check the receipt store."
            ),
            note=f"{where}: {code}",
            **base,
        )
    if context.dirty:
        # A receipt signs a commit; edits that are not in HEAD were never verified,
        # so no receipt at HEAD may stand in for them.
        pending = context.required
        commands = "; ".join(_verify_command(context, name) for name in pending)
        return Decision(
            code=UNCOMMITTED,
            action="continue",
            message=(
                f"worktree-gate: {len(changed)} path(s) changed but {context.repo} has uncommitted changes, so no "
                f"receipt at {context.commit[:12]} covers them. Commit the work, then run `{commands}`."
            ),
            note="worktree has uncommitted changes; receipts at HEAD do not cover them",
            stale=pending,
            **base,
        )
    missing = tuple(name for name in context.required if name not in passed and name not in stale)
    stale_presets = tuple(name for name in context.required if name in stale and name not in passed)
    if not missing and not stale_presets:
        return Decision(code=PRESENT, note="every required preset has a receipt for this commit", **base)
    return Decision(
        code=STALE if not missing else MISSING,
        action="continue",
        message=_continue_message(context, missing, {name: stale[name] for name in stale_presets}, len(changed)),
        missing=missing,
        stale=stale_presets,
        **base,
    )


def _config_invalid_decision(detail: str, changed: int, env: Mapping[str, str] | None) -> Decision:
    """Fail closed inside a board task when the shared config cannot be read."""
    source = env if env is not None else _environ()
    board = str(source.get("HERMES_KANBAN_BOARD") or "").strip()
    task = str(source.get("HERMES_KANBAN_TASK") or "").strip()
    if not board or not task:
        return Decision(code=CONTEXT_UNAVAILABLE, note=detail, changed=changed)
    return Decision(
        code=CONFIG_INVALID,
        action="continue",
        message=(
            f"worktree-gate: shared config cannot be read: {detail}. Fix the reported key before claiming this "
            "turn is verified; the pre_verify gate cannot read receipts until the config parses."
        ),
        note=detail,
        changed=changed,
        board=board,
        task=task,
    )


def _continue_message(context: Context, missing: Sequence[str], stale: Mapping[str, str], changed: int) -> str:
    """Name the missing/stale preset and the one command that fixes it."""
    parts: list[str] = []
    if missing:
        parts.append(f"no current passing receipt for {', '.join(missing)}")
    if stale:
        seen = ", ".join(sorted({commit[:12] for commit in stale.values()}))
        parts.append(f"a stale receipt for {', '.join(stale)} at {seen}")
    names = (*missing, *stale)
    commands = "; ".join(_verify_command(context, name) for name in names)
    return (
        f"worktree-gate: {changed} path(s) changed and {context.board}/{context.task} at "
        f"{context.commit[:12]} has {', '.join(parts)}. Run `{commands}` and then "
        f"`hermes gate review-run --board {shlex.quote(context.board)} --task {shlex.quote(context.task)} "
        f"--repo {shlex.quote(str(context.repo))}`, "
        "or `hermes gate collect` to see the receipts this host already holds."
    )


def _verify_command(context: Context, preset: str) -> str:
    return (
        f"hermes gate verify {shlex.quote(preset)} --board {shlex.quote(context.board)} "
        f"--task {shlex.quote(context.task)} --repo {shlex.quote(str(context.repo))}"
    )


def _context(env: Mapping[str, str] | None = None) -> Context:
    source = env if env is not None else _environ()
    root = config.hermes_root()
    try:
        settings = config.load_settings(root=root)
    except ContractError as exc:
        raise _ConfigInvalid(str(exc)) from exc
    board = str(source.get("HERMES_KANBAN_BOARD") or "").strip()
    if not board:
        raise _Unavailable("no board: HERMES_KANBAN_BOARD is unset")
    if not manifest.BOARD_SLUG.match(board):
        raise _Unavailable(f"board slug {board!r} is not a valid board name")
    task = str(source.get("HERMES_KANBAN_TASK") or "").strip()
    if not task:
        raise _Unavailable("no task: HERMES_KANBAN_TASK is unset")
    try:
        validate_task(task)
    except ContractError as exc:
        raise _Unavailable(f"task id {task!r} is not valid") from exc
    board_path = root.joinpath(*BOARD_SUBDIR, board)
    try:
        loaded = manifest.load_manifest(board_path / MANIFEST_NAME)
        if settings.allow_repo_overlay:
            overlay = manifest.load_overlay(loaded.repo_root, loaded.base_ref, board, timeout=GIT_TIMEOUT_SECONDS)
            if overlay is not None:
                loaded = manifest.load_manifest(board_path / MANIFEST_NAME, overlay=overlay)
    except (OSError, subprocess.SubprocessError, ContractError) as exc:
        raise _Unavailable(f"{board_path / MANIFEST_NAME}: {exc}") from exc
    if loaded.board_slug != board:
        raise _Unavailable(f"{board_path / MANIFEST_NAME}: board_slug {loaded.board_slug!r} does not match {board!r}")
    workspace = _task_workspace(board_path / TASK_DB_NAME, task)
    from_env = str(source.get("HERMES_KANBAN_WORKSPACE") or "").strip()
    if workspace:
        repo = Path(workspace).expanduser()
    elif from_env:
        repo = Path(from_env).expanduser()
    else:
        repo = loaded.repo_root
    commit = _git_head(repo)
    if not commit:
        raise _Unavailable(f"{repo}: cannot read HEAD")
    try:
        required = manifest.effective_required(loaded.presets)
    except ContractError as exc:
        raise _Unavailable(f"{board_path / MANIFEST_NAME}: {exc}") from exc
    return Context(
        board=board,
        task=task,
        repo=repo,
        commit=commit,
        tree=_git_tree(repo, commit),
        manifest_digest=loaded.digest,
        required=required,
        root=root,
        state_dir=settings.state_dir,
        dirty=_git_dirty(repo),
    )


def _task_workspace(db: Path, task: str) -> str:
    """The task's recorded worktree, read-only, from a primary-key lookup."""
    if not db.is_file():
        raise _Unavailable(f"{db}: not a file")
    try:
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=DB_TIMEOUT_SECONDS)
    except sqlite3.Error as exc:
        raise _Unavailable(f"{db}: {exc}") from exc
    try:
        row = connection.execute("SELECT workspace_path FROM tasks WHERE id = ?", (task,)).fetchone()
    except sqlite3.Error as exc:
        raise _Unavailable(f"{db}: {exc}") from exc
    finally:
        connection.close()
    if row is None:
        raise _Unavailable(f"{db}: no task row for {task}")
    return str(row[0] or "").strip()


def _git_probe(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        proc = run_git(["-C", str(repo), *args], timeout=GIT_TIMEOUT_SECONDS)
        return decode_output(proc, code="WORKTREE_INTERRUPTED")
    except (OSError, subprocess.SubprocessError, ContractError) as exc:
        raise _Unavailable(f"{repo}: {exc}") from exc


def _git_head(repo: Path) -> str:
    proc = _git_probe(repo, "rev-parse", "HEAD")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _git_tree(repo: Path, commit: str) -> str:
    proc = _git_probe(repo, "rev-parse", f"{commit}^{{tree}}")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _git_dirty(repo: Path) -> bool:
    """Whether the worktree holds edits HEAD does not (tracked or untracked)."""
    try:
        return repo_is_dirty(repo, timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError, ContractError) as exc:
        raise _Unavailable(f"{repo}: {exc}") from exc


def _receipt_dirs(context: Context, env: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    source = env if env is not None else _environ()
    candidates: list[Path] = []
    from_env = str(source.get("HERMES_EVIDENCE_DIR") or "").strip()
    if from_env:
        candidates.append(Path(from_env).expanduser())
    candidates.extend(evidence.profile_evidence_dirs(context.root))
    candidates.append(context.state_dir / "receipts")
    seen: set[Path] = set()
    ordered: list[Path] = []
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)
    return tuple(ordered)


def _task_receipts(dirs: Iterable[Path], board: str, task: str) -> list[Path]:
    """Only this task's receipts, and an unreadable directory is not "no receipts"."""
    prefix = f"{board}--{task}--"
    found: list[Path] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            raise _Unavailable(f"{directory}: {exc}") from exc
        found.extend(
            entry for entry in entries if entry.name.startswith(prefix) and entry.suffix == ".json" and entry.is_file()
        )
    return found


def _receipt_key(context: Context) -> bytes:
    try:
        settings = config.load_settings(root=context.root)
        path = (
            config.expand_path(settings.evidence_key_file.strip(), "evidence_key_file")
            if (settings.evidence_key_file or "").strip()
            else None
        )
    except ContractError as exc:
        raise _Unavailable(str(exc)) from exc
    candidate = path or (context.state_dir / evidence.RECEIPT_KEY_NAME)
    try:
        return evidence.validate_key(candidate, forbidden_roots=(context.repo,))
    except ContractError as exc:
        raise _Unavailable(f"{candidate}: {exc}") from exc


def _read_receipts(
    context: Context, env: Mapping[str, str] | None = None
) -> tuple[dict[str, Path], dict[str, str], list[tuple[Path, str]]]:
    """``(passed, stale, tampered)`` for one task at one commit."""
    key = _receipt_key(context)
    current: list[dict[str, Any]] = []
    stale: dict[str, str] = {}
    tampered: list[tuple[Path, str]] = []
    for path in _task_receipts(_receipt_dirs(context, env), context.board, context.task):
        try:
            receipt, signature = evidence.read_receipt(path)
            version = evidence.check_receipt(receipt, signature, key, path=path)
        except ContractError as exc:
            if exc.code == "RECEIPT_INVALID":
                tampered.append((path, exc.code))
            continue
        fields = evidence.describe(receipt)
        if fields["board"] != context.board or fields["task"] != context.task:
            continue
        if fields["commit"] != context.commit:
            stale[fields["preset"]] = fields["commit"]
            continue
        current.append({**fields, "version": version, "path": str(path)})
    passed: dict[str, Path] = {}
    for preset in context.required:
        newest = evidence.deciding_receipt(current, preset, manifest=context.manifest_digest, tree=context.tree)
        if newest is not None and evidence.passes(newest):
            passed[preset] = Path(newest["path"])
    return passed, stale, tampered


def _shadow_state_dir() -> Path:
    try:
        return config.load_settings().state_dir
    except ContractError:
        return config.resolve_state_dir(_environ(), {}, config.hermes_root())


def _append_shadow(line: Mapping[str, Any]) -> None:
    """One JSON line per turn, appended to ``<state_dir>/pre-verify-shadow.log``."""
    path = Path(_shadow_state_dir()) / SHADOW_LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(line), sort_keys=True) + "\n")


def _enforce_now() -> bool:
    """Resolve enforcement for this turn so a fixed shared config takes effect at once."""
    if _CONFIG.enforce is not None:
        return _CONFIG.enforce
    try:
        return config.load_settings().enforce
    except ContractError:
        # Unreadable shared config: fail closed so the CONFIG_INVALID directive reaches the worker.
        return True


def _resolve_enforce(ctx: Any) -> bool | None:
    getter = getattr(ctx, "get_config", None)
    if getter is not None:
        try:
            value = getter("enforce", None)
        except Exception:  # pragma: no cover - rejected config path
            value = None
        if value is not None:
            return config.truthy(value)
    try:
        config.load_settings()
    except ContractError as exc:
        # Never let a broken shared config unload the plugin: keep the gate command
        # and hook registered; each turn will report CONFIG_INVALID and fail closed
        # on enforce until the file parses again, then follow the file's own value.
        LOGGER.warning(
            "worktree-gate: shared config unreadable (%s); keeping the gate command and pre_verify hook "
            "registered; pre_verify will report CONFIG_INVALID and fail closed on enforce while the file is broken",
            exc,
        )
    return None


def _environ() -> Mapping[str, str]:
    import os

    return os.environ
