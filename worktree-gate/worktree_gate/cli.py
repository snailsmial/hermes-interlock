"""``hermes gate <subcommand>`` and the standalone ``hermes-gate`` console script.

``verify`` is the only command that executes board code, and it does so on a
single host-wide queue: one ``flock`` on ``<state_dir>/verify.lock`` serialises
every verification across every board (``lock_free`` skips only the per-preset
guard, never that host lock), the child environment is reduced to ``SAFE_ENV``
plus ``HERMES_EVIDENCE_DIR``, and each run is supervised as a process group so a
timeout kills the whole group (SIGTERM, then SIGKILL after a grace period) and
a normal exit still SIGKILLs any child left in that group. On Windows the child
is created suspended, placed in a kill-on-close Job Object, then resumed. Both
output streams are captured into the run's evidence directory, and the signed
receipt is published atomically.

``collect`` and ``review-run`` are readers: they verify existing receipts with
the one host-shared key (``<state_dir>/receipt.key``, or
``HERMES_GATE_EVIDENCE_KEY_FILE``) across every profile evidence directory -
``<hermes_root>/profiles/<name>/evidence``, an explicit ``--evidence-dir``,
``HERMES_EVIDENCE_DIR`` - and the verify runner's own ``<state_dir>/receipts``
last, which stays optional. Receipt v2 names the signing key in
``builder.keyid``, so a receipt from another key fails as
``EVIDENCE_FOREIGN_KEY`` rather than as a tamper; a v1 receipt is refused unless
``--allow-v1-receipt`` is passed. ``review-run`` decides ``ready`` or
``blocked`` from those receipts and prints the paths it used, then publishes its
own decision as one more receipt (``externalParameters.preset`` ``_review``,
``verification_signal`` ``review-run``) so the review it performed is itself
auditable.

``verification_signal`` is a signed ``externalParameters`` field naming which
gate command observed the verification: ``verify`` for one preset run,
``review-run`` for the review harness's decision over a task's preset receipts.
``approve-merge`` requires it, which is why a plain ``verify`` receipt cannot be
turned into a merge approval.

Threat model: honest, not flattering. The HMAC-SHA256 key is readable by any
agent running as the same OS user, so receipts are *integrity* evidence, not
authenticity: this build cannot tell an operator's signature from an agent's.
What it can do is refuse to invent consensus. ``approve-merge`` mints nothing -
it re-derives the merge attestation from a receipt it did not sign, a head it
read from git, and a nonce the *human* typed on ``/dev/tty``; it refuses inside
an agent task (``HERMES_KANBAN_TASK``) and on a non-TTY. No command in this
module signs a verdict the verification process did not observe.

``migrate-presets`` and ``reclaim`` move a board's v1 leftovers forward:
the ``name<TAB>command`` preset registry and string-valued presets become v2
manifest objects, and a finished worktree is retired without discarding a
branch that still carries unmerged commits. Both are idempotent and refuse on
ambiguity instead of guessing.

``allowlist`` is read-only: ``--check`` diffs the gate subcommands a read-only
reviewer needs against the ``allowed_runners`` entry for the role that owns
``--profile`` in ``<hermes_root>/role-guard.yaml`` (parsed as YAML data, never
written, and without importing ``role-guard``); it exits 0 on an exact match,
1 on drift and 2 when the config is missing, malformed or unsafe. ``--print``
emits the sorted reviewer set as one YAML line ready to paste into
``allowed_runners``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import _platform, config, evidence, harvest, manifest, verify, worktrees
from .errors import ContractError
from .git_output import decode_output, run_git

BOARDS_SUBDIR = ("kanban", "boards")

#: Signed receipt field naming which gate command observed the verification.
SIGNAL_FIELD = "verification_signal"
SIGNAL_VERIFY = "verify"
SIGNAL_REVIEW_RUN = "review-run"

#: Reserved preset name for a review receipt. The manifest preset grammar
#: (``^[a-z0-9][a-z0-9-]*$``) cannot produce a leading underscore, so a board
#: preset can never collide with it.
REVIEW_PRESET = "_review"

#: POSIX attestation path; the Windows console pair is ``CONIN$``/``CONOUT$``.
ATTESTATION_TTY_PATH = _platform.ATTESTATION_TTY_POSIX
NONCE_BYTES = 4


def resolve_board(arg_board: str | None, env: Mapping[str, str] | None = None) -> str:
    """``--board`` > ``HERMES_KANBAN_BOARD`` > fail closed."""
    source = os.environ if env is None else env
    board = (arg_board or source.get("HERMES_KANBAN_BOARD") or "").strip()
    if not board:
        raise ContractError("MANIFEST_MISSING", "no board: pass --board or set HERMES_KANBAN_BOARD")
    if not manifest.BOARD_SLUG.match(board):
        raise ContractError("MANIFEST_INVALID", f"board_slug {board!r}")
    return board


def manifest_path(board: str, root: Path | None = None) -> Path:
    return (root or config.hermes_root()).joinpath(*BOARDS_SUBDIR, board, "orchestration.json")


def load_board(board: str, settings: config.Settings | None = None, root: Path | None = None) -> manifest.Manifest:
    if not manifest.BOARD_SLUG.match(board):
        raise ContractError("MANIFEST_INVALID", f"board_slug {board!r}")
    path = manifest_path(board, root)
    loaded = manifest.load_manifest(path)
    if loaded.board_slug != board:
        raise ContractError(
            "MANIFEST_INVALID", f"{path}: board_slug {loaded.board_slug!r} does not match board {board!r}"
        )
    if settings is not None and settings.allow_repo_overlay:
        overlay = manifest.load_overlay(loaded.repo_root, loaded.base_ref, board)
        if overlay is not None:
            loaded = manifest.load_manifest(path, overlay=overlay)
    return loaded


#: Gate subcommands a read-only reviewer needs, sorted, under any runner key.
REVIEWER_SUBCOMMANDS = ("collect", "review-run", "verify")
#: Operator-only subcommands refused when they appear in an allowlist.
DEFAULT_OPERATOR_ONLY_COMMANDS = ("approve-merge",)
ROLE_GUARD_NAME = "role-guard.yaml"
_RUNNER_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_SUBCOMMAND_NAME = re.compile(r"^(?:\*|[A-Za-z0-9_.-]+)$")


def _invalid_config(path: Path, detail: str) -> ContractError:
    return ContractError("CONFIG_INVALID", f"{path}: {detail}")


def _load_role_guard(path: Path) -> Mapping[str, Any]:
    """Read ``role-guard.yaml`` as data; never imports role-guard and never writes."""
    if not path.is_file():
        raise _invalid_config(path, "role configuration is missing")
    try:
        import yaml
    except ImportError:  # pragma: no cover - PyYAML is a declared dependency
        raise _invalid_config(path, "PyYAML is required to parse role-guard.yaml") from None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _invalid_config(path, f"cannot be read: {exc}") from None
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        raise _invalid_config(path, "not valid YAML") from None
    if not isinstance(data, Mapping):
        raise _invalid_config(path, "must be a mapping of settings")
    return data


def _string_list(value: Any, *, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ContractError("CONFIG_INVALID", f"{what} must be a list of strings")
    return tuple(item.strip() for item in value)


def _role_runners(spec: Mapping[str, Any], role: str, path: Path) -> dict[str, tuple[str, ...]]:
    raw = spec.get("allowed_runners", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise _invalid_config(path, f"role {role!r} allowed_runners must be a mapping")
    runners: dict[str, tuple[str, ...]] = {}
    for binary, subcommands in raw.items():
        if not isinstance(binary, str) or not _RUNNER_NAME.match(binary):
            raise _invalid_config(path, f"role {role!r} allowed_runners has invalid binary {binary!r}")
        if not isinstance(subcommands, list):
            raise _invalid_config(path, f"role {role!r} runner {binary!r} subcommands must be a list")
        compiled: list[str] = []
        for sub in subcommands:
            if not isinstance(sub, str) or not _SUBCOMMAND_NAME.match(sub.strip()):
                raise _invalid_config(path, f"role {role!r} runner {binary!r} has invalid subcommand {sub!r}")
            compiled.append(sub.strip())
        runners[binary] = tuple(compiled)
    return runners


def _role_for_profile(data: Mapping[str, Any], profile: str, path: Path) -> tuple[str, dict[str, tuple[str, ...]]]:
    """Resolve ``profile`` to its role and compiled ``allowed_runners``."""
    if not profile:
        raise ContractError("UNMAPPED_PROFILE", f"no --profile: cannot resolve a role in {path}")
    operators = _string_list(data.get("operator_profiles"), what=f"{path}: operator_profiles")
    role_map = data.get("roles")
    if not isinstance(role_map, Mapping) or not role_map:
        raise _invalid_config(path, "roles must be a non-empty mapping")
    if profile in operators:
        raise ContractError(
            "UNMAPPED_PROFILE", f"{profile!r} is an operator profile and owns no role allowlist ({path})"
        )
    compiled: dict[str, dict[str, tuple[str, ...]]] = {}
    matches: list[str] = []
    for name, spec in role_map.items():
        if not isinstance(name, str) or not name.strip():
            raise _invalid_config(path, f"role name {name!r} must be a non-empty string")
        if not isinstance(spec, Mapping):
            raise _invalid_config(path, f"role {name!r} must be a mapping")
        profiles = spec.get("profiles")
        if not isinstance(profiles, list) or not all(isinstance(p, str) and p.strip() for p in profiles):
            raise _invalid_config(path, f"role {name!r} profiles must be a list of profile names")
        compiled[name] = _role_runners(spec, name, path)
        if profile in {p.strip() for p in profiles}:
            matches.append(name)
    if not matches:
        raise ContractError("UNMAPPED_PROFILE", f"profile {profile!r} is not mapped to a role in {path}")
    if len(matches) > 1:
        raise _invalid_config(path, f"profile {profile!r} is mapped to multiple roles: {', '.join(sorted(matches))}")
    return matches[0], compiled[matches[0]]


def _operator_only_commands(data: Mapping[str, Any], path: Path) -> tuple[str, ...]:
    if "operator_only_commands" not in data:
        return DEFAULT_OPERATOR_ONLY_COMMANDS
    raw = data["operator_only_commands"]
    if raw is None:
        return ()
    commands = _string_list(raw, what=f"{path}: operator_only_commands")
    if not all(_SUBCOMMAND_NAME.match(command) and command != "*" for command in commands):
        raise _invalid_config(path, "operator_only_commands must be concrete subcommand names")
    return commands


def _allowlist_diff(required: tuple[str, ...], actual: tuple[str, ...]) -> tuple[list[str], list[str], bool]:
    """Return ``(missing, extra, wildcard)`` for one runner."""
    if "*" in actual:
        return [], ["*"], True
    actual_set = set(actual)
    missing = sorted(set(required) - actual_set)
    extra = sorted(actual_set - set(required))
    return missing, extra, False


def _receipt_key_path(settings: config.Settings) -> Path:
    """The host-shared key file: the configured path, else ``<state_dir>/receipt.key``."""
    configured = (settings.evidence_key_file or "").strip()
    if configured:
        return config.expand_path(configured, "evidence_key_file")
    return settings.state_dir / evidence.RECEIPT_KEY_NAME


def _receipt_key(settings: config.Settings, *, forbidden_roots: tuple[Path, ...] = ()) -> bytes:
    return evidence.validate_key(_receipt_key_path(settings), forbidden_roots=forbidden_roots)


def receipt_signal(receipt: Mapping[str, Any]) -> str:
    """The signed ``verification_signal`` of a receipt, ``""`` for pre-signal evidence."""
    params = receipt.get("externalParameters")
    params = params if isinstance(params, Mapping) else {}
    value = params.get(SIGNAL_FIELD)
    return value if isinstance(value, str) else ""


def sign_with_signal(receipt: dict[str, Any], signal: str) -> dict[str, Any]:
    """Stamp which command observed the verification; call before signing."""
    params = receipt.get("externalParameters")
    if not isinstance(params, dict):  # pragma: no cover - build_receipt always makes one
        raise ContractError("RECEIPT_INVALID", "receipt has no externalParameters object")
    params[SIGNAL_FIELD] = signal
    return receipt


def open_attestation_tty() -> Any:
    """Open the operator's terminal; a redirected or piped invocation is refused, not guessed at."""
    return _platform.open_attestation_tty()


def resolve_task_head(layout: worktrees.Layout, task: str) -> tuple[str, str]:
    """The commit a task would be merged from: the worktree HEAD, else the task branch."""
    path = layout.path_for(task)
    branch = layout.branch_for(task)
    worktree_head = _git_field(path, "HEAD") if path.is_dir() else ""
    branch_head = _git_field(layout.repo_root, f"refs/heads/{branch}")
    if worktree_head and branch_head and worktree_head != branch_head:
        raise ContractError(
            "WORKTREE_AMBIGUOUS",
            f"{path} is at {worktree_head}, but branch {branch} is at {branch_head}; refusing to pick one",
        )
    head = worktree_head or branch_head
    if not head:
        raise ContractError("WORKTREE_MISSING", f"neither {path} nor branch {branch} exists for {task}")
    return head, branch


def read_preset_registry(path: Path) -> list[tuple[str, str]]:
    """Parse a v1 ``name<TAB>command`` preset registry, one preset per non-comment line."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ContractError("MANIFEST_MISSING", str(path)) from exc
    except OSError as exc:
        raise ContractError("MANIFEST_INVALID", f"{path}: {exc}") from exc
    entries: list[tuple[str, str]] = []
    seen: dict[str, int] = {}
    for number, line in enumerate(raw.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, _, command = line.partition("\t")
        name, command = name.strip(), command.strip()
        if not name or not command:
            raise ContractError("MANIFEST_INVALID", f"{path}:{number}: expected `name<TAB>command`")
        if name in seen:
            raise ContractError("PRESET_CONFLICT", f"{path}:{number}: {name} already declared on line {seen[name]}")
        seen[name] = number
        entries.append((name, command))
    return entries


def _stage_manifest(path: Path, payload: Mapping[str, Any]) -> Path:
    """Write one unique temp file with the target's mode, fsync it, and validate the exact bytes."""
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            _platform.apply_staged_mode(handle.fileno(), tmp, mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        manifest.load_manifest(tmp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def write_manifest_atomic(path: Path, payload: Mapping[str, Any]) -> Path:
    """Write a manifest only after the exact bytes have passed manifest validation."""
    tmp = _stage_manifest(path, payload)
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        fd = os.open(path.parent, os.O_RDONLY)
    except OSError:  # pragma: no cover - platform without dir fsync
        return path
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def migrate_board_presets(path: Path, registry: Path | None, *, dry_run: bool) -> dict[str, Any]:
    """Move one board's presets from the v1 shapes to v2 objects, or refuse on ambiguity."""
    raw = manifest.load_json(path)
    presets = raw.get("presets", {})
    if not isinstance(presets, Mapping):
        raise ContractError("MANIFEST_INVALID", f"{path}: presets must be an object")
    migrated: dict[str, Any] = {}
    changes: list[dict[str, str]] = []
    for name, body in presets.items():
        if isinstance(body, str):
            migrated[name] = {"command": body}
            changes.append({"preset": name, "action": "converted", "command": body, "from": str(path)})
        elif isinstance(body, Mapping):
            migrated[name] = dict(body)
        else:
            raise ContractError("MANIFEST_INVALID", f"{path}: preset {name} is {type(body).__name__}")
    if registry is not None and registry.is_file():
        for name, command in read_preset_registry(registry):
            existing = migrated.get(name)
            if existing is not None:
                have = existing.get("command") if isinstance(existing, Mapping) else None
                if have != command:
                    raise ContractError(
                        "PRESET_CONFLICT",
                        f"{registry} declares {name} = {command!r} while {path} has {have!r}; refusing to pick one",
                    )
                continue
            migrated[name] = {"command": command}
            changes.append({"preset": name, "action": "added", "command": command, "from": str(registry)})
    version = raw.get("schema_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version not in (1, 2):
        raise ContractError("MANIFEST_UNSUPPORTED_VERSION", f"{path}: schema_version {version!r}")
    payload = dict(raw)
    payload["presets"] = migrated
    if version != 2:
        payload["schema_version"] = 2
    changed = bool(changes) or version != 2
    if changed and dry_run:
        _stage_manifest(path, payload).unlink(missing_ok=True)
    written = False
    if changed and not dry_run:
        write_manifest_atomic(path, payload)
        written = True
    return {
        "manifest": str(path),
        "registry": str(registry) if registry is not None and registry.is_file() else "",
        "schema_version": {"from": version, "to": 2},
        "changes": changes,
        "written": written,
        "dry_run": dry_run,
    }


def cmd_migrate_presets(args: argparse.Namespace) -> int:
    root = config.hermes_root()
    board = resolve_board(args.board)
    path = manifest_path(board, root)
    if args.registry:
        registry = Path(args.registry).expanduser()
        if not registry.is_file():
            raise ContractError("MANIFEST_MISSING", str(registry))
    else:
        registry = root / "bin" / "verify-presets.conf"
    report = migrate_board_presets(path, registry, dry_run=bool(args.dry_run))
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"manifest {path} (schema {report['schema_version']['from']} -> {report['schema_version']['to']})")
        print(f"registry {report['registry'] or '<none>'}")
        for item in report["changes"]:
            print(f"  {item['action']:9} {item['preset']:24} {item['command']}  ({item['from']})")
        if not report["changes"]:
            print("  unchanged")
        if report["dry_run"]:
            print("wrote nothing (--dry-run)")
        else:
            print("wrote manifest" if report["written"] else "no write")
    return 0


def reclaim_candidates(layout: worktrees.Layout, task: str | None) -> list[str]:
    """The task to reclaim, or every directory under the layout's worktree dir."""
    if task:
        worktrees._validate_task(task)
        return [task]
    directory = layout.repo_root / layout.worktree_dir
    if not directory.is_dir():
        return []
    return sorted(item.name for item in directory.iterdir() if item.is_dir() and not item.is_symlink())


def plan_reclaim(layout: worktrees.Layout, task: str, entries: Mapping[Path, str], base: str) -> dict[str, str]:
    """Decide one worktree's fate; raises instead of guessing when it cannot be judged."""
    path = layout.path_for(task)
    branch = layout.branch_for(task)
    branch_ref = f"refs/heads/{branch}"
    plan = {"task": task, "path": str(path), "branch": branch, "status": "reclaimable"}
    if path not in entries:
        if path.exists():
            raise ContractError(
                "WORKTREE_AMBIGUOUS",
                f"{path} exists but is not a registered worktree, so its state cannot be judged; removing it could "
                "discard work (git worktree prune first if it is a leftover)",
            )
        return {**plan, "status": "absent"}
    if entries[path] != branch_ref:
        raise ContractError(
            "WORKTREE_INTERRUPTED",
            f"{path} is on {entries[path] or 'a detached HEAD'}, expected {branch_ref}",
        )
    if worktrees._is_dirty(path, ignored=True):
        raise ContractError(
            "WORKTREE_DIRTY",
            f"{path} has uncommitted or ignored files; reclaim would delete them, so commit, discard or clean first",
        )
    ahead = worktrees._ahead_count(layout.repo_root, base, branch_ref)
    if ahead:
        plural = "commit" if ahead == 1 else "commits"
        raise ContractError(
            "WORKTREE_DIVERGED",
            f"{branch} has {ahead} {plural} not reachable from {layout.base_ref}; "
            "the worktree stays and the branch is never deleted",
        )
    return plan


def cmd_reclaim(args: argparse.Namespace) -> int:
    layout, source = _layout(args)
    worktrees._ensure_repo(layout)
    worktrees._prune(layout.repo_root)
    entries = worktrees._worktree_entries(layout.repo_root)
    base = worktrees._resolve_base(layout)
    task = (getattr(args, "task", "") or "").strip() or None
    candidates = reclaim_candidates(layout, task)
    plans = [plan_reclaim(layout, name, entries, base) for name in candidates]
    reclaimed: list[str] = []
    if args.apply:
        for plan in plans:
            if plan["status"] != "reclaimable":
                continue
            proc = worktrees._git(layout.repo_root, "worktree", "remove", plan["path"])
            if proc.returncode != 0:
                raise worktrees._fail("WORKTREE_INTERRUPTED", f"git worktree remove {plan['path']}", proc)
            plan["status"] = "reclaimed"
            reclaimed.append(plan["path"])
        if reclaimed:
            worktrees._prune(layout.repo_root)
    report = {
        "layout": source,
        "repo_root": str(layout.repo_root),
        "base_ref": layout.base_ref,
        "apply": bool(args.apply),
        "candidates": plans,
        "reclaimed": reclaimed,
    }
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        verb = "reclaimed" if args.apply else "would reclaim"
        for plan in plans:
            print(f"  {plan['task']:24} {plan['status']:12} {plan['path']}")
        for path in reclaimed:
            print(f"{verb} {path}")
        if not reclaimed:
            print("nothing to reclaim" if not any(p["status"] == "reclaimable" for p in plans) else "dry run only")
        print(f"branches kept: {layout.branch_prefix}<task> is never deleted")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    print(f"hermes_root       {root}")
    print(
        f"shared_config     {config.shared_config_path(root)}"
        f"{'' if config.shared_config_path(root).is_file() else ' (absent)'}"
    )
    print(f"state_dir         {settings.state_dir}")
    print(f"lock              {settings.lock_path}")
    print(f"receipts          {settings.receipts_dir}")
    key = _receipt_key_path(settings)
    try:
        evidence.validate_key(key)
        print(f"evidence_key      {key} (usable)")
    except ContractError as exc:
        print(f"evidence_key      {key} ({exc})")
    board = (args.board or os.environ.get("HERMES_KANBAN_BOARD") or "").strip()
    if board:
        try:
            loaded = load_board(resolve_board(board, {"HERMES_KANBAN_BOARD": board}), settings, root)
            print(
                f"manifest          {manifest_path(board, root)} (v{loaded.schema_version}, "
                f"{len(loaded.presets)} presets)"
            )
        except ContractError as exc:
            print(f"manifest          {exc}")
    print(
        "hermes-gate       "
        + (
            "on PATH"
            if any((Path(p) / "hermes-gate").exists() for p in os.environ.get("PATH", "").split(os.pathsep) if p)
            else "not on PATH"
        )
    )
    return 0


def cmd_keygen(args: argparse.Namespace) -> int:
    out = args.out or str(config.load_settings().state_dir / evidence.RECEIPT_KEY_NAME)
    path = evidence.keygen(out, force=False)
    print(f"created {path} (mode 0600, {evidence.KEY_MIN_BYTES} bytes)")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    loaded = load_board(resolve_board(args.board), settings)
    print(f"board {loaded.board_slug} v{loaded.schema_version} repo={loaded.repo_root} base={loaded.base_ref}")
    for preset in loaded.presets.values():
        bits = [f"source={preset.source}"]
        if preset.lock_free:
            bits.append("lock_free")
        if preset.timeout_seconds:
            bits.append(f"timeout={preset.timeout_seconds}s")
        if preset.workdir:
            bits.append(f"workdir={preset.workdir}")
        print(f"  {preset.name:32} {preset.command[:80]}  [{', '.join(bits)}]")
    return 0


def _git_field(repo_root: Path, rev: str) -> str:
    proc = run_git(["-C", str(repo_root), "rev-parse", rev])
    return decode_output(proc, code="WORKTREE_INTERRUPTED").stdout.strip() if proc.returncode == 0 else ""


def _git_dirty(repo_root: Path) -> bool:
    return worktrees.repo_is_dirty(repo_root)


def _resolve_task(arg_task: str | None) -> str:
    task = (arg_task or os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    if not task:
        raise ContractError("TASK_INVALID", "pass --task or set HERMES_KANBAN_TASK")
    worktrees._validate_task(task)
    if ".." in task:
        raise ContractError("TASK_INVALID", repr(task))
    return task


def _manifest_digest(path: Path) -> str:
    try:
        return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise ContractError("MANIFEST_MISSING", f"{path}: {exc}") from exc


def receipt_dirs(args: argparse.Namespace, root: Path, settings: config.Settings) -> tuple[Path, ...]:
    """Every directory this host may hold receipts in, deduplicated and ordered."""
    candidates = [Path(item).expanduser() for item in (getattr(args, "evidence_dir", None) or ())]
    from_env = (os.environ.get("HERMES_EVIDENCE_DIR") or "").strip()
    if from_env:
        candidates.append(Path(from_env).expanduser())
    candidates.extend(evidence.profile_evidence_dirs(root))
    candidates.append(settings.receipts_dir)
    seen: set[Path] = set()
    ordered: list[Path] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)
    return tuple(ordered)


def collect_receipts(
    dirs: Sequence[Path],
    key: bytes,
    *,
    board: str = "",
    task: str = "",
    commit: str = "",
    allow_legacy: bool = False,
) -> dict[str, Any]:
    """Verify every receipt in ``dirs``; report the accepted ones and every refusal."""
    verified: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for directory in dirs:
        for path in evidence.read_receipts(directory):
            try:
                receipt, signature = evidence.read_receipt(path)
            except ContractError as exc:
                rejected.append({"path": str(path), "code": exc.code, "detail": exc.detail})
                continue
            try:
                version = evidence.check_receipt(receipt, signature, key, allow_legacy=allow_legacy, path=path)
            except ContractError as exc:
                rejected.append({"board": "", "task": "", "path": str(path), "code": exc.code, "detail": exc.detail})
                continue
            fields = evidence.describe(receipt)
            fields["signal"] = receipt_signal(receipt)
            if board and fields["board"] != board:
                continue
            if task and fields["task"] != task:
                continue
            if commit and fields["commit"] != commit:
                continue
            verified.append({**fields, "version": version, "path": str(path)})
    verified.sort(key=lambda item: (item["board"], item["task"], item["preset"], item["path"]))
    rejected.sort(key=lambda item: item["path"])
    return {"dirs": [str(directory) for directory in dirs], "verified": verified, "rejected": rejected}


def cmd_collect(args: argparse.Namespace) -> int:
    """Verify receipts across the profile evidence dirs; exit 1 if any is refused."""
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    key = _receipt_key(settings)
    report = collect_receipts(
        receipt_dirs(args, root, settings),
        key,
        board=(args.board or "").strip(),
        task=(args.task or "").strip(),
        commit=(args.head or "").strip(),
        allow_legacy=args.allow_v1_receipt,
    )
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        for item in report["verified"]:
            print(f"verified {item['board']}/{item['task']} {item['preset']} {item['commit'][:12]} {item['path']}")
        for item in report["rejected"]:
            print(f"rejected {item['path']} {item['code']}: {item['detail']}")
        for directory in report["dirs"]:
            print(f"searched {directory}")
        print(f"verified {len(report['verified'])}, rejected {len(report['rejected'])}")
    return 1 if report["rejected"] else 0


def _receipt_priority(item: Mapping[str, Any]) -> tuple[float, str]:
    raw = item.get("recorded_at")
    stamp = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else float("-inf")
    return (-stamp, str(item.get("path", "")))


def _blocks_task(item: Mapping[str, Any], board: str, task: str) -> bool:
    item_board = item.get("board")
    item_task = item.get("task")
    if item_board == board and item_task == task:
        return True
    if not item_board and not item_task:
        name = Path(str(item.get("path", ""))).name
        return name.startswith(f"{board}--{task}--") or "--" not in name
    return False


def cmd_review_run(args: argparse.Namespace) -> int:
    """Decide ready/blocked from the receipts of one task at one commit."""
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    board = resolve_board(args.board)
    loaded = load_board(board, settings, root)
    task = _resolve_task(args.task)
    repo_root = Path(args.repo).expanduser() if args.repo else loaded.repo_root
    commit = (args.head or "").strip() or _git_field(repo_root, "HEAD")
    if not commit:
        raise ContractError("WORKTREE_MISSING", f"cannot resolve HEAD in {repo_root}")
    expected_manifest = loaded.digest
    expected_tree = _git_field(repo_root, f"{commit}^{{tree}}")
    required = manifest.effective_required(loaded.presets, tuple(dict.fromkeys(args.require)) if args.require else None)
    key = _receipt_key(settings)
    report = collect_receipts(
        receipt_dirs(args, root, settings),
        key,
        board=board,
        task=task,
        commit=commit,
        allow_legacy=args.allow_v1_receipt,
    )
    findings: list[dict[str, Any]] = []
    for preset in required:
        candidates = [
            item
            for item in report["verified"]
            if item["preset"] == preset
            and (
                item.get("version") == 1
                or (
                    item.get("manifest") == expected_manifest
                    and (not expected_tree or item.get("tree") == expected_tree)
                )
            )
        ]
        newest = min(candidates, key=_receipt_priority) if candidates else None
        if newest is not None and newest["exit_code"] == 0 and not newest.get("timed_out"):
            findings.append({"preset": preset, "status": "verified", "receipt": newest["path"]})
        else:
            findings.append({"preset": preset, "status": "failing" if candidates else "missing", "receipt": None})
            if candidates and loaded.presets[preset].fail_fast:
                break
    blocking = [item for item in report["rejected"] if _blocks_task(item, board, task)]
    ready = all(item["status"] == "verified" for item in findings) and not blocking
    decision = "ready" if ready else "blocked"
    used = [item["receipt"] for item in findings if item["receipt"]]
    review_path = publish_review_receipt(
        key=key,
        settings=settings,
        board=board,
        task=task,
        commit=commit,
        tree=expected_tree,
        required=required,
        ready=ready,
        manifest_digest=expected_manifest,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "decision": decision,
                    "board": board,
                    "task": task,
                    "commit": commit,
                    "required": list(required),
                    "presets": findings,
                    "receipts": used,
                    "review_receipt": str(review_path),
                    "rejected": blocking,
                    "dirs": report["dirs"],
                },
                sort_keys=True,
            )
        )
    else:
        print(f"decision {decision} for {board}/{task} at {commit}")
        for item in findings:
            suffix = f" {item['receipt']}" if item["receipt"] else ""
            print(f"  {item['preset']:32} {item['status']}{suffix}")
        for item in blocking:
            print(f"  rejected {item['path']} ({item['code']})")
        print("receipts " + (" ".join(used) if used else "<none>"))
        print(f"review {review_path}")
    return 0 if ready else 1


def publish_review_receipt(
    *,
    key: bytes,
    settings: config.Settings,
    board: str,
    task: str,
    commit: str,
    tree: str,
    required: Sequence[str],
    ready: bool,
    manifest_digest: str,
) -> Path:
    """Record the review decision as a ``review-run`` receipt; it is evidence, not a verdict."""
    now = time.time()
    receipt = evidence.build_receipt(
        key=key,
        board=board,
        task=task,
        preset=REVIEW_PRESET,
        checks=tuple(required),
        commit=commit,
        tree=tree,
        manifest_digest=manifest_digest,
        exit_code=0 if ready else 1,
        timed_out=False,
        started=now,
        ended=now,
        runner=SIGNAL_REVIEW_RUN,
    )
    sign_with_signal(receipt, SIGNAL_REVIEW_RUN)
    return evidence.write_receipt(settings.receipts_dir, receipt, evidence.sign(key, receipt))


def cmd_approve_merge(args: argparse.Namespace) -> int:
    """Human-only merge attestation over a review-run receipt; this command signs nothing."""
    if (os.environ.get("HERMES_KANBAN_TASK") or "").strip():
        raise ContractError(
            "OPERATOR_ONLY",
            "HERMES_KANBAN_TASK is set, so this runs inside an agent task; a merge approval is a human action",
        )
    task = _resolve_task(args.task)
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    board = resolve_board(args.board)
    layout, _ = _layout(args)
    tty = open_attestation_tty()
    try:
        key = _receipt_key(settings)
        path = Path(args.receipt).expanduser()
        receipt, signature = evidence.read_receipt(path)
        allow_legacy = bool(args.allow_legacy_receipt)
        evidence.check_receipt(receipt, signature, key, allow_legacy=allow_legacy, path=path)
        fields = evidence.describe(receipt)
        if fields["board"] != board or fields["task"] != task:
            raise ContractError(
                "RECEIPT_INVALID", f"{path}: attests {fields['board']}/{fields['task']}, not {board}/{task}"
            )
        signal = receipt_signal(receipt)
        if signal != SIGNAL_REVIEW_RUN:
            if signal:
                raise ContractError(
                    "RECEIPT_NOT_REVIEW",
                    f"{path}: {SIGNAL_FIELD} is {signal!r}, so this is not a {SIGNAL_REVIEW_RUN} receipt",
                )
            if not allow_legacy:
                raise ContractError(
                    "EVIDENCE_SIGNAL_MISSING",
                    f"{path}: no {SIGNAL_FIELD}; pass --allow-legacy-receipt for pre-signal evidence",
                )
        if fields["preset"] != REVIEW_PRESET:
            raise ContractError(
                "RECEIPT_NOT_REVIEW",
                f"{path}: preset is {fields['preset']!r}, expected {REVIEW_PRESET!r}",
            )
        loaded = load_board(board, settings, root)
        missing_presets = sorted(set(manifest.effective_required(loaded.presets)) - set(fields["checks"]))
        if missing_presets:
            raise ContractError(
                "RECEIPT_INVALID",
                f"{path}: review receipt does not cover required presets: {', '.join(missing_presets)}",
            )
        deps = receipt.get("resolvedDependencies")
        attested_manifest = deps.get("manifest", "") if isinstance(deps, Mapping) else ""
        if not attested_manifest:
            raise ContractError("RECEIPT_INVALID", f"{path}: receipt records no manifest digest")
        current_manifest = loaded.digest
        if attested_manifest != current_manifest:
            raise ContractError(
                "RECEIPT_INVALID",
                f"{path}: manifest digest {attested_manifest} does not match current {current_manifest}",
            )
        if fields["exit_code"] != 0:
            raise ContractError(
                "RECEIPT_INVALID", f"{path}: review decision exit code {fields['exit_code']}, needs 0 (ready)"
            )
        head, branch = resolve_task_head(layout, task)
        attested = str(fields["commit"])
        if attested != head:
            raise ContractError("HEAD_DRIFT", f"{task} on {branch} is at {head}, but the receipt attests {attested}")
        nonce = secrets.token_hex(NONCE_BYTES)
        tty.write(
            f"approve-merge {board}/{task}\n"
            f"  branch  {branch}\n"
            f"  head    {head}\n"
            f"  checks  {', '.join(fields['checks']) or '<none>'}\n"
            f"  manifest {attested_manifest}\n"
            f"  receipt {path}\n"
            f"Type the nonce to attest this merge, or anything else to refuse.\n"
            f"nonce: {nonce}\n"
        )
        typed = tty.read_line(float(settings.tty_approval_timeout_seconds))
        # Windows getwch() can hand back lone surrogates for non-BMP input: encode
        # with surrogatepass so a mismatch is ATTESTATION_FAILED, never a traceback.
        if not hmac.compare_digest(typed.encode("utf-8", errors="surrogatepass"), nonce.encode("utf-8")):
            raise ContractError("ATTESTATION_FAILED", f"{board}/{task} at {head}: nonce not matched, nothing approved")
        attestation = {
            "attestation": "approve-merge",
            "recorded_by": "human-operator",
            "board": board,
            "task": task,
            "branch": branch,
            "head": head,
            "receipt": str(path),
            "keyid": evidence.keyid(key),
            "nonce_sha256": hashlib.sha256(nonce.encode("utf-8")).hexdigest(),
            "tty": _platform.attestation_label(),
            "attested_at": round(time.time(), 3),
        }
    finally:
        tty.close()
    written = harvest.write_attestation(settings.state_dir, board, task, attestation)
    if args.json:
        print(json.dumps(attestation, sort_keys=True))
    else:
        print(f"approved {board}/{task} at {head} (branch {branch})")
        print(f"attested with {path}; wrote {written}; nothing was signed - a merge is still a human action")
    return 0


def cmd_harvest_check(args: argparse.Namespace) -> int:
    """Report whether the approved merge is inside the target ref, read-only."""
    try:
        return _harvest_check(args)
    except ContractError as exc:
        print(f"hermes-gate: {exc}", file=sys.stderr)
        return harvest.exit_code(exc.code)


def _harvest_check(args: argparse.Namespace) -> int:
    task = _resolve_task(args.task)
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    board = resolve_board(args.board)
    loaded = load_board(board, settings, root)
    repo_root = Path(args.repo).expanduser() if args.repo else loaded.repo_root
    path = (
        Path(args.attestation).expanduser()
        if args.attestation
        else harvest.default_attestation_path(settings.state_dir, board, task)
    )
    record = harvest.read_record(path)
    verdict = harvest.judge(
        repo_root=repo_root,
        board=board,
        task=task,
        target_ref=loaded.base_ref,
        record=record,
        path=path,
        state_dir=settings.state_dir,
    )
    if args.json:
        print(json.dumps(verdict.as_dict(), sort_keys=True))
    else:
        print(f"harvested {task}: {verdict.head} is an ancestor of {verdict.ref} (at {verdict.ref_sha})")
        print(f"attested by {verdict.attestation}; the target ref was not moved or checked out")
    return harvest.EXIT_HARVESTED


def cmd_verify(args: argparse.Namespace) -> int:
    """Run one preset on the host-wide queue and publish a signed receipt."""
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    board = resolve_board(args.board)
    loaded = load_board(board, settings, root)
    if loaded.board_slug != board:
        raise ContractError("MANIFEST_INVALID", f"board_slug {loaded.board_slug!r} does not match board {board!r}")
    preset = loaded.presets.get(args.preset)
    if preset is None:
        raise ContractError("PRESET_UNKNOWN", args.preset)
    task = _resolve_task(args.task)
    profile = (args.profile or os.environ.get("HERMES_PROFILE") or "").strip()
    if not profile:
        raise ContractError("PROFILE_REQUIRED", "pass --profile or set HERMES_PROFILE")
    repo_root = Path(args.repo).expanduser() if args.repo else loaded.repo_root
    forbidden_roots = (
        (repo_root,) if repo_root.resolve() == loaded.repo_root.resolve() else (repo_root, loaded.repo_root)
    )
    key = _receipt_key(settings, forbidden_roots=forbidden_roots)
    commit = _git_field(repo_root, "HEAD")
    tree = _git_field(repo_root, "HEAD^{tree}")
    if not commit or not tree:
        raise ContractError("WORKTREE_MISSING", f"cannot read HEAD in {repo_root}")
    if _git_dirty(repo_root):
        raise ContractError("WORKTREE_DIRTY", f"{repo_root}: commit or clean uncommitted changes before verify")

    result = verify.run_preset(
        preset,
        board=board,
        task=task,
        repo_root=repo_root,
        state_dir=settings.state_dir,
        lock_timeout_seconds=settings.lock_timeout_seconds,
        extra_safe_env=settings.extra_safe_env,
        profile=profile,
        default_timeout_seconds=settings.cmd_timeout_seconds,
    )
    after_commit = _git_field(repo_root, "HEAD")
    after_tree = _git_field(repo_root, f"{after_commit}^{{tree}}") if after_commit else ""
    if after_commit != commit or after_tree != tree or _git_dirty(repo_root):
        raise ContractError(
            "WORKTREE_DRIFT",
            f"{repo_root}: HEAD or the working tree changed while {preset.name} ran; nothing signed",
        )
    try:
        current_manifest = load_board(board, settings, root)
    except ContractError as exc:
        raise ContractError(
            "MANIFEST_DRIFT",
            f"{manifest_path(board, root)}: manifest or overlay changed while "
            f"{preset.name} ran; nothing signed ({exc.code})",
        ) from exc
    if current_manifest.digest != loaded.digest:
        raise ContractError(
            "MANIFEST_DRIFT",
            f"{manifest_path(board, root)}: manifest or overlay changed while {preset.name} ran; nothing signed",
        )
    receipt = evidence.build_receipt(
        key=key,
        board=board,
        task=task,
        preset=preset.name,
        checks=(preset.name,),
        commit=commit,
        tree=tree,
        manifest_digest=loaded.digest,
        exit_code=result.exit_code,
        timed_out=result.timed_out,
        started=result.started,
        ended=result.ended,
        runner=profile,
        attempts=result.attempts,
    )
    sign_with_signal(receipt, SIGNAL_VERIFY)
    path = evidence.write_receipt(settings.receipts_dir, receipt, evidence.sign(key, receipt))
    print(
        json.dumps(
            {
                "board": board,
                "task": task,
                "preset": preset.name,
                "commit": commit,
                "tree": tree,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "attempts": result.attempts,
                "receipt": str(path),
                "raw_output_paths": [str(item) for item in result.output_paths],
                "cleanup": list(result.cleanup),
            },
            sort_keys=True,
        )
    )
    if result.timed_out:
        raise ContractError("COMMAND_TIMEOUT", f"{preset.name}: {result.evidence_dir}")
    return result.exit_code


def cmd_allowlist(args: argparse.Namespace) -> int:
    """Print the reviewer set or diff it against the role's allowlist (read-only)."""
    runner = (args.runner or "").strip()
    if not runner or not _RUNNER_NAME.match(runner):
        raise ContractError("CONFIG_INVALID", f"invalid --runner {args.runner!r}")
    if args.print_:
        print(f"{runner}: [{', '.join(REVIEWER_SUBCOMMANDS)}]")
        return 0
    profile = (args.profile or "").strip()
    path = config.hermes_root() / ROLE_GUARD_NAME
    data = _load_role_guard(path)
    role, runners = _role_for_profile(data, profile, path)
    operator_only = _operator_only_commands(data, path)
    for binary, subcommands in sorted(runners.items()):
        for sub in subcommands:
            if sub in operator_only:
                raise ContractError(
                    "ALLOWLIST_OPERATOR_ONLY",
                    f"role {role!r} runner {binary!r} lists operator-only {sub!r} in {path}",
                )
    missing, extra, wildcard = _allowlist_diff(REVIEWER_SUBCOMMANDS, runners.get(runner, ()))
    print(f"role {role} profile {profile} runner {runner}")
    if missing:
        print(f"  missing: {', '.join(missing)}")
    if extra:
        note = " (wildcard grants every subcommand, including operator-only ones)" if wildcard else ""
        print(f"  extra: {', '.join(extra)}{note}")
    if not missing and not extra:
        print("  match")
        return 0
    print("  drift")
    return 1


def _layout(args: argparse.Namespace) -> tuple[worktrees.Layout, str]:
    """Manifest layout when one is readable, Python defaults otherwise."""
    root = config.hermes_root()
    settings = config.load_settings(root=root)
    board = (args.board or os.environ.get("HERMES_KANBAN_BOARD") or "").strip()
    repo_override = Path(args.repo).expanduser() if args.repo else None
    layout: worktrees.Layout | None = None
    source = "default"
    if board:
        board = resolve_board(args.board)
        path = manifest_path(board, root)
        if not path.is_file():
            raise ContractError("MANIFEST_MISSING", str(path))
        loaded = load_board(board, settings, root)
        layout = worktrees.Layout(
            repo_root=repo_override or loaded.repo_root,
            worktree_dir=loaded.worktree_dir,
            branch_prefix=loaded.branch_prefix,
            base_ref=loaded.base_ref,
            lock_dir=settings.state_dir / "locks",
        )
        source = "manifest"
    if layout is None:
        layout = worktrees.Layout(repo_root=repo_override or worktrees.discover_repo_root())
    return layout, source


def cmd_prepare(args: argparse.Namespace) -> int:
    layout, source = _layout(args)
    result = worktrees.prepare(args.task, layout)
    print(f"prepared {result.path} ({result.action}, branch {result.branch}, layout {source})")
    return 0


def cmd_heal(args: argparse.Namespace) -> int:
    layout, source = _layout(args)
    result = worktrees.heal(args.task, layout)
    print(f"healed {result.path} ({result.action}, branch {result.branch}, layout {source})")
    return 0


def dispatch(args: argparse.Namespace) -> int:
    """Run one subcommand; a handler's ``ContractError`` becomes exit 2 on the host CLI path too."""
    handler = getattr(args, "handler", None)
    if handler is None:  # pragma: no cover - argparse always sets it
        raise ContractError("USAGE", "no subcommand handler")
    try:
        return int(handler(args) or 0)
    except ContractError as exc:
        print(f"hermes-gate: {exc}", file=sys.stderr)
        return 2


def setup(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach every `gate` subcommand; used by `hermes gate` and `hermes-gate`."""
    subs = parser.add_subparsers(dest="command", required=True)

    doctor = subs.add_parser("doctor", help="show resolved paths, key status, manifest health")
    doctor.add_argument("--board")
    doctor.set_defaults(handler=cmd_doctor)

    keygen = subs.add_parser("keygen", help="create a 0600 HMAC key (refuses to overwrite)")
    keygen.add_argument("--out")
    keygen.set_defaults(handler=cmd_keygen)

    check = subs.add_parser("check", help="validate a board manifest and list presets")
    check.add_argument("--board")
    check.set_defaults(handler=cmd_check)

    harvest_check = subs.add_parser(
        "harvest-check",
        help="check that the operator-approved merge is inside the target ref",
        description=(
            "Answer one question, read-only: is the commit the operator approved with approve-merge an "
            "ancestor of the board's configured target ref (the manifest base_ref)? The verdict comes from "
            "`git merge-base --is-ancestor`; the Harvest card's branch_name is never consulted, because a card "
            "field is a claim and ancestry is an observation. Only merge-commit and fast-forward merges preserve "
            "the attested commit's ancestry; squash or rebase merges create a new SHA and exit 3. The target ref "
            "is always the board's orchestration.json base_ref, so a board without a manifest is refused rather "
            "than judged against HEAD. The merge attestation is read from "
            "<state_dir>/attestations/<board>/<task>.json, or from --attestation for a record an operator "
            "captured; a missing or unreadable attestation is its own refusal, never a pass. The only write is "
            "one audit line in <state_dir>/harvest.log: the target ref is never moved, fetched or checked out."
        ),
        epilog=(
            "Exit codes: 0 harvested, 3 the attested commit is not an ancestor of the ref (both sides are "
            "named), 4 no readable attestation, 2 a usage or contract error (no orchestration.json for the "
            "board, a record attesting another board, task or commit, or an unresolvable target ref)."
        ),
    )
    harvest_check.add_argument("task")
    harvest_check.add_argument("--board")
    harvest_check.add_argument(
        "--repo", help="repo root (default: the manifest repo_root; the target ref still comes from the manifest)"
    )
    harvest_check.add_argument("--attestation", help="attestation file (default under <state_dir>/attestations)")
    harvest_check.add_argument("--json", action="store_true", help="machine-readable verdict")
    harvest_check.set_defaults(handler=cmd_harvest_check)

    approve = subs.add_parser(
        "approve-merge",
        help="human-only TTY merge attestation over a review-run receipt",
        description=(
            "Attest a merge as a human operator. The receipt must come from review-run (its signed "
            "verification_signal must be 'review-run'), must be for this board and task, must record a "
            "ready decision (exit code 0), and must attest the commit the task branch is actually at. "
            "The command then prints a nonce on /dev/tty, requires it typed back within "
            "tty_approval_timeout_seconds, and persists the record to "
            "<state_dir>/attestations/<board>/<task>.json. Nothing is signed: an attestation is human "
            "input, and receipts come from verification."
        ),
        epilog=(
            "Refusals: HERMES_KANBAN_TASK set (an agent task cannot approve a merge), no interactive TTY, "
            "a verify receipt (RECEIPT_NOT_REVIEW), a pre-signal receipt without --allow-legacy-receipt "
            "(EVIDENCE_SIGNAL_MISSING), or a drifted head (HEAD_DRIFT, which names both commits)."
        ),
    )
    approve.add_argument("task")
    approve.add_argument("--board")
    approve.add_argument("--repo")
    approve.add_argument("--receipt", required=True, help="receipt file published by review-run")
    approve.add_argument(
        "--allow-legacy-receipt",
        action="store_true",
        help="accept a pre-signal receipt (v1, or v2 written before verification_signal); never a verify receipt",
    )
    approve.add_argument("--json", action="store_true", help="machine-readable attestation")
    approve.set_defaults(handler=cmd_approve_merge)

    migrate = subs.add_parser(
        "migrate-presets",
        help="convert a board's v1 presets (registry + string bodies) to v2",
        description=(
            "Move one board forward: presets declared as bare strings become v2 objects, schema_version "
            "becomes 2, and presets found only in the v1 registry <hermes_root>/bin/verify-presets.conf "
            "(name<TAB>command per line) are added. Idempotent: a second run reports no changes and writes "
            "nothing. The manifest is replaced only after the new bytes validate."
        ),
        epilog=(
            "Refusals: a preset declared with different commands in the registry and the manifest, a name "
            "declared twice in the registry (PRESET_CONFLICT naming both paths), or an explicit --from that "
            "does not exist (MANIFEST_MISSING). Nothing is written on a refusal."
        ),
    )
    migrate.add_argument("--board")
    migrate.add_argument(
        "--from", dest="registry", help="v1 registry file (default <hermes_root>/bin/verify-presets.conf)"
    )
    migrate.add_argument("--dry-run", action="store_true", help="report the changes without writing")
    migrate.add_argument("--json", action="store_true")
    migrate.set_defaults(handler=cmd_migrate_presets)

    reclaim = subs.add_parser(
        "reclaim",
        help="retire a finished worktree without discarding unmerged state",
        description=(
            "Remove the checkout of a task whose branch is fully reachable from the board's base ref and whose "
            "directory is clean. The branch itself is never deleted, so nothing unmerged is ever lost. Without "
            "TASK every directory under worktree_dir is judged. Dry run unless --apply is passed."
        ),
        epilog=(
            "Refusals: uncommitted changes (WORKTREE_DIRTY), commits not on the base ref (WORKTREE_DIVERGED, names "
            "the count), a directory sitting on another branch (WORKTREE_INTERRUPTED), or a directory that is not a "
            "registered worktree at all (WORKTREE_AMBIGUOUS). A refusal removes nothing, not even the candidates it "
            "could judge."
        ),
    )
    reclaim.add_argument("task", nargs="?", help="task id (default: every worktree under worktree_dir)")
    reclaim.add_argument("--board")
    reclaim.add_argument("--repo")
    reclaim.add_argument("--apply", action="store_true", help="actually remove the worktrees; default is a plan")
    reclaim.add_argument("--json", action="store_true")
    reclaim.set_defaults(handler=cmd_reclaim)

    prepare = subs.add_parser(
        "prepare",
        help="materialize a task worktree from the board manifest (idempotent)",
        description=(
            "Materialize a task worktree at <repo>/<worktree_dir>/<task> on branch <branch_prefix><task>. "
            "The layout comes from the board manifest; without one, Python defaults apply "
            "(.worktrees, wt/, HEAD), so no shell hook is required. Re-running is idempotent: an existing "
            "registered worktree is left unchanged, and a worktree whose directory was removed is re-attached "
            "to its existing branch."
        ),
    )
    prepare.add_argument("task")
    prepare.add_argument("--board")
    prepare.add_argument("--repo", help="repo root (default: the manifest repo_root, else the current git work tree)")
    prepare.set_defaults(handler=cmd_prepare)

    heal = subs.add_parser(
        "heal",
        help="repair a missing or stale task worktree without discarding local work",
        description=(
            "Recreate a missing task worktree or re-register a stale one. Local work is never discarded: a "
            "worktree with commits beyond the base ref is refused, and uncommitted changes are left intact."
        ),
    )
    heal.add_argument("task")
    heal.add_argument("--board")
    heal.add_argument("--repo", help="repo root (default: the manifest repo_root, else the current git work tree)")
    heal.set_defaults(handler=cmd_heal)

    verify = subs.add_parser(
        "verify",
        help="run one preset under the host-wide lock",
        description=(
            "Run one board preset on the host-wide verification queue. The queue is one flock on the shared "
            "state_dir (HERMES_GATE_STATE_DIR), not one per board, so every verify run serialises host-wide: "
            "two boards cannot build at the same time. A lock_free preset still takes that host lock; the flag "
            "only skips the per-preset concurrency guard."
        ),
        epilog=(
            "Child environment: only SAFE_ENV names, the host's extra_safe_env and the preset's env_by_profile "
            "allowlist are inherited, plus HERMES_EVIDENCE_DIR; agent tokens and other secrets never reach the "
            "build. workdir is resolved and refused (MANIFEST_INVALID) if it escapes the repository, including via a "
            "symlink. Timeout and exit: preset timeout_seconds (0 uses cmd_timeout_seconds; 0 there means none) sends "
            "SIGTERM to the whole process group, then SIGKILL after a grace period; once the leader exits SIGKILL is "
            "still sent to its process group even if the pipes already closed, so a redirected background child in "
            "that group cannot survive. A child that calls setsid() leaves the group and can survive; its pipes are "
            "drained only for the grace window. The direct child is always reaped. On Windows the child is created "
            "suspended, assigned to the kill-on-close Job Object, then resumed, so it runs no code outside the job. "
            "max_attempts retries a failed or timed-out preset until that limit; each attempt keeps its own logs "
            "(stdout.log/stderr.log, then stdout.<n>.log/stderr.<n>.log) and the final attempt count is recorded as "
            "attempts in the JSON output and result.attempts in the receipt. cleanup_hooks run after the preset "
            "under the same supervision. Stdout and stderr are drained, bounded and reported as raw_output_paths; the "
            "signed receipt is written atomically (tmp + rename)."
        ),
    )
    verify.add_argument("preset")
    verify.add_argument("--board")
    verify.add_argument("--task")
    verify.add_argument(
        "--repo", help="tree to run the preset in (default: the manifest repo_root, e.g. a task worktree)"
    )
    verify.add_argument("--profile", help="profile name for env_by_profile and the receipt runner field")
    verify.set_defaults(handler=cmd_verify)

    collect = subs.add_parser(
        "collect",
        help="verify signed receipts across the profiles' evidence dirs",
        description=(
            "Verify every receipt this host can see and report the ones that hold. Directories: each "
            "--evidence-dir, HERMES_EVIDENCE_DIR, <hermes_root>/profiles/<name>/evidence and, last, the "
            "verify runner's <state_dir>/receipts, which stays optional. All of them are read with the one "
            "host-shared key, so a receipt from another key fails as EVIDENCE_FOREIGN_KEY - a different "
            "failure from a tampered payload - and a v1 receipt is refused unless the legacy flag is passed."
        ),
        epilog=(
            "Legacy: a v1 receipt carries no builder.keyid, so its only check is the HMAC; pass "
            f"{evidence.LEGACY_FLAG} to accept one and only for evidence written before v2."
        ),
    )
    collect.add_argument("--board")
    collect.add_argument("--task")
    collect.add_argument("--head", help="only receipts for this commit")
    collect.add_argument("--evidence-dir", action="append", default=[], help="extra evidence dir (repeatable)")
    collect.add_argument("--allow-v1-receipt", action="store_true", help="accept pre-v2 receipts (HMAC only)")
    collect.add_argument("--json", action="store_true", help="machine-readable report")
    collect.set_defaults(handler=cmd_collect)

    review_run = subs.add_parser(
        "review-run",
        help="decide ready/blocked from a task's receipts",
        description=(
            "Print the review decision for one task at one commit plus the receipt paths it used. Every "
            "required preset needs a v2 receipt for that commit with exit code 0; a refused receipt that "
            "names this board and task blocks the decision. Required presets default to the board manifest's "
            "presets and can be narrowed with --require; skip_names declared by the selected presets are "
            "then applied transitively (including to names passed with --require). A preset with fail_fast "
            "(default true) stops the inspection after the first preset with a failing receipt; set "
            "fail_fast: false on that preset to keep reporting later ones."
        ),
    )
    review_run.add_argument("--board")
    review_run.add_argument("--task")
    review_run.add_argument("--head", help="commit to review (default: HEAD of --repo)")
    review_run.add_argument("--repo", help="repo or worktree whose HEAD is reviewed")
    review_run.add_argument(
        "--require",
        action="append",
        default=[],
        help="preset that must pass (repeatable; still subject to skip_names of the other selected presets)",
    )
    review_run.add_argument("--evidence-dir", action="append", default=[], help="extra evidence dir (repeatable)")
    review_run.add_argument("--allow-v1-receipt", action="store_true", help="accept pre-v2 receipts (HMAC only)")
    review_run.add_argument("--json", action="store_true", help="machine-readable decision")
    review_run.set_defaults(handler=cmd_review_run)

    allowlist = subs.add_parser("allowlist", help="diff the reviewer command allowlist (read-only)")
    allowlist.add_argument("--board")
    allowlist.add_argument("--profile", default="reviewer")
    allowlist.add_argument("--runner", default="hermes-gate")
    group = allowlist.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--print", dest="print_", action="store_true")
    allowlist.set_defaults(handler=cmd_allowlist)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes-gate", description="Worktree, verification and review-evidence gate")
    return setup(parser)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return dispatch(args)


def command_entry(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - CLI shim
    return main(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
