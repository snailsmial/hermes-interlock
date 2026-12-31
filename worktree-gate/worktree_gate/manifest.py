"""``orchestration.json`` v2: validation, defaults, and the restricted repo overlay.

Host manifest keys (any other key is refused with ``MANIFEST_UNKNOWN_KEY``)::

    schema_version   1 or 2; a v1 manifest is normalized to v2 in memory only
    board_slug       board the manifest belongs to
    repo_root        absolute path of the primary checkout (reported as ``main.path``)
    base_ref         ref the task worktrees start from (``refs/…``)
    project_id       optional project identifier
    worktree_dir     relative directory holding task worktrees (default ``.worktrees``)
    branch_prefix    task branch prefix (default ``wt/``)
    presets          name → preset, at least one
    integrate        free-form integration settings, passed through unchanged

Preset keys::

    command          required shell command
    workdir          relative subdirectory, no ``..`` (default "")
    timeout_seconds  10–7200, 0 means the host default
    lock_free        host-only serial flag: allow concurrent runs
    cleanup_hooks    host-only: commands run after the preset
    env_by_profile   host-only: environment names exposed to each profile
    skip_names       presets this run must skip; sorted, deduplicated, must be declared
    fail_fast        stop at the first failing preset (default true)
    max_attempts     attempts per run, 1–10 (default 1)

A preset run is identified as ``<preset>:<task id>`` (see ``preset_identity``).

Merge order:

1. host presets are validated, host-only keys included;
2. overlay presets are validated and restricted to ``command``, ``workdir`` and
   ``timeout_seconds``; the serial flag ``lock_free`` stays host-owned, so an
   overlay preset is always serial and an overlay can never loosen a host preset;
3. a name declared in both places fails closed with ``PRESET_CONFLICT`` naming
   both sources instead of silently shadowing;
4. the merged set is derived: ``skip_names`` is sorted, deduplicated and checked
   against the merged preset names, so it may name an overlay preset; defaults
   are materialized;
5. ``to_dict()`` materializes the result. ``main`` emits ``path`` and nothing
   else — ``worktree_dir``, ``branch_prefix`` and ``base_ref`` stay top-level,
   so no derived field is duplicated per checkout.

Nothing here writes a manifest: a v1 file is normalized in memory and stays
untouched on disk, because migration is an explicit command.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .errors import ContractError
from .git_output import decode_output, run_git

PRESET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")
BOARD_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\Z")
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\Z")
RELATIVE_PATH = re.compile(r"^(?![A-Za-z]:)(?![\\/])(?!(?:.*[\\/])?\.\.(?:[\\/]|$)).+\Z")
SUPPORTED_VERSIONS = (1, 2)

# Host-only keys: an overlay that can set these could escalate privileges
# (secret env passthrough, arbitrary cleanup commands, unserialized runs).
OVERLAY_ALLOWED = frozenset({"command", "workdir", "timeout_seconds"})
HOST_ONLY = frozenset({"env_by_profile", "cleanup_hooks", "lock_free"})
DERIVED = frozenset({"skip_names", "fail_fast", "max_attempts"})

OVERLAY_PRESET_KEYS = OVERLAY_ALLOWED
OVERLAY_KEYS = frozenset({"presets"})
HOST_PRESET_KEYS = OVERLAY_PRESET_KEYS | HOST_ONLY | DERIVED
HOST_KEYS = frozenset(
    {
        "schema_version",
        "board_slug",
        "repo_root",
        "base_ref",
        "project_id",
        "worktree_dir",
        "branch_prefix",
        "presets",
        "integrate",
    }
)
OUTPUT_ONLY_KEYS = frozenset({"main"})
REQUIRED = ("schema_version", "board_slug", "repo_root", "base_ref", "presets")

SCHEMA_DIR = Path(__file__).resolve().parent / "schema"
SCHEMAS = {
    "orchestration": "orchestration.v2.schema.json",
    "overlay": "overlay.v2.schema.json",
}


@dataclass
class Preset:
    name: str
    command: str
    workdir: str = ""
    timeout_seconds: int = 0
    lock_free: bool = False
    cleanup_hooks: tuple[str, ...] = ()
    env_by_profile: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    skip_names: tuple[str, ...] = ()
    fail_fast: bool = True
    max_attempts: int = 1
    source: str = "host"

    @property
    def serial(self) -> bool:
        """A lock-free preset is the only one that may run beside another."""
        return not self.lock_free

    def identity(self, task_id: str) -> str:
        return preset_identity(self.name, task_id)


@dataclass(frozen=True)
class Overlay:
    """A repo overlay body plus the git spec and exact blob bytes it was read from."""

    data: Mapping[str, Any]
    source: str = "overlay"
    raw: bytes | None = None


@dataclass
class Manifest:
    schema_version: int
    board_slug: str
    repo_root: Path
    base_ref: str
    presets: dict[str, Preset]
    project_id: str = ""
    worktree_dir: str = ".worktrees"
    branch_prefix: str = "wt/"
    integrate: Mapping[str, Any] = field(default_factory=dict)
    overlay_used: bool = False
    digest: str = ""

    @property
    def main(self) -> dict[str, str]:
        """The primary checkout, as the only derived path this module emits."""
        return {"path": str(self.repo_root)}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "board_slug": self.board_slug,
            "repo_root": str(self.repo_root),
            "base_ref": self.base_ref,
            "project_id": self.project_id,
            "worktree_dir": self.worktree_dir,
            "branch_prefix": self.branch_prefix,
            "integrate": dict(self.integrate),
            "main": self.main,
            "presets": {name: _preset_dict(preset) for name, preset in sorted(self.presets.items())},
        }


def _require(condition: bool, code: str, detail: str = "") -> None:
    if not condition:
        raise ContractError(code, detail)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _strings(value: Any, *, sequence: bool = False) -> bool:
    if isinstance(value, str):
        return not sequence
    if sequence:
        return (
            isinstance(value, Sequence)
            and not isinstance(value, (bytes, bytearray))
            and all(isinstance(item, str) for item in value)
        )
    return False


def _unknown_keys(mapping: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if not unknown:
        return
    named = f"unknown key {unknown[0]!r}" if len(unknown) == 1 else f"unknown keys {unknown}"
    raise ContractError("MANIFEST_UNKNOWN_KEY", f"{named} in {where}")


def _relative_path_ok(value: Any) -> bool:
    """A path relative to the repository on every OS: no drive, root or ``..``."""
    if not isinstance(value, str) or not RELATIVE_PATH.match(value):
        return False
    for path_type in (PurePosixPath, PureWindowsPath):
        path = path_type(value)
        if path.drive or path.root or path.anchor or ".." in path.parts:
            return False
    return True


def effective_required(presets: Mapping[str, Preset], required: Sequence[str] | None = None) -> tuple[str, ...]:
    """Resolve the presets a run requires, applying ``skip_names`` until stable."""
    selected = set(presets if required is None else required)
    unknown = sorted(name for name in selected if name not in presets)
    _require(not unknown, "PRESET_UNKNOWN", ", ".join(unknown))
    while True:
        skipped = {name for preset_name in selected for name in presets[preset_name].skip_names}
        remaining = selected - skipped
        if remaining == selected:
            break
        selected = remaining
    _require(bool(selected), "MANIFEST_INVALID", "skip_names removes every required preset")
    return tuple(sorted(selected))


def preset_identity(name: str, task_id: str) -> str:
    """``<preset>:<task id>`` — the key a preset run is logged, locked and receipted under."""
    _require(isinstance(name, str) and bool(PRESET_NAME.match(name)), "MANIFEST_INVALID", f"preset name {name!r}")
    _require(isinstance(task_id, str) and bool(TASK_ID.match(task_id)), "MANIFEST_INVALID", f"task id {task_id!r}")
    return f"{name}:{task_id}"


def _validate_preset(name: str, body: Any, *, overlay: bool) -> None:
    _require(isinstance(name, str) and bool(PRESET_NAME.match(name)), "MANIFEST_INVALID", f"preset name {name!r}")
    _require(isinstance(body, Mapping), "MANIFEST_INVALID", f"preset {name!r} is not an object")
    if overlay:
        extra = sorted(set(body) - OVERLAY_PRESET_KEYS)
        unknown = [key for key in extra if key not in HOST_PRESET_KEYS]
        host_only = [key for key in extra if key in HOST_PRESET_KEYS]
        if unknown:
            raise ContractError("MANIFEST_UNKNOWN_KEY", f"unknown key {unknown[0]!r} in overlay preset {name!r}")
        _require(not host_only, "OVERLAY_FORBIDDEN", f"preset {name!r} sets {host_only}")
    else:
        _unknown_keys(body, HOST_PRESET_KEYS, f"preset {name!r}")
    command = body.get("command")
    _require(isinstance(command, str) and command.strip() != "", "MANIFEST_INVALID", f"preset {name!r} command")
    if "workdir" in body:
        workdir = body["workdir"]
        _require(isinstance(workdir, str), "MANIFEST_INVALID", f"preset {name!r} workdir")
        if workdir != "":
            _require(
                _relative_path_ok(workdir),
                "MANIFEST_INVALID",
                f"preset {name!r} workdir must be relative without '..'",
            )
    if "timeout_seconds" in body:
        timeout = body["timeout_seconds"]
        _require(
            _is_int(timeout) and (timeout == 0 or 10 <= timeout <= 7200),
            "MANIFEST_INVALID",
            f"preset {name!r} timeout_seconds",
        )
    if "lock_free" in body:
        _require(isinstance(body["lock_free"], bool), "MANIFEST_INVALID", f"preset {name!r} lock_free")
    if "cleanup_hooks" in body:
        _require(
            _strings(body["cleanup_hooks"], sequence=True),
            "MANIFEST_INVALID",
            f"preset {name!r} cleanup_hooks",
        )
    if "env_by_profile" in body:
        env = body["env_by_profile"]
        _require(isinstance(env, Mapping), "MANIFEST_INVALID", f"preset {name!r} env_by_profile")
        for profile, names in env.items():
            _require(
                isinstance(profile, str) and _strings(names, sequence=True),
                "MANIFEST_INVALID",
                f"preset {name!r} env_by_profile[{profile!r}]",
            )
    if "skip_names" in body:
        skip = body["skip_names"]
        _require(_strings(skip, sequence=True), "MANIFEST_INVALID", f"preset {name!r} skip_names")
        bad = [item for item in skip if not PRESET_NAME.match(item)]
        _require(not bad, "MANIFEST_INVALID", f"preset {name!r} skip_names {bad}")
        duplicated = sorted({item for item in skip if skip.count(item) > 1})
        _require(not duplicated, "MANIFEST_INVALID", f"preset {name!r} duplicate skip_names {duplicated}")
    if "fail_fast" in body:
        _require(isinstance(body["fail_fast"], bool), "MANIFEST_INVALID", f"preset {name!r} fail_fast")
    if "max_attempts" in body:
        attempts = body["max_attempts"]
        _require(_is_int(attempts) and 1 <= attempts <= 10, "MANIFEST_INVALID", f"preset {name!r} max_attempts")


def _build_preset(name: str, body: Mapping[str, Any], *, source: str) -> Preset:
    return Preset(
        name=name,
        command=str(body["command"]),
        workdir=str(body.get("workdir") or ""),
        timeout_seconds=int(body.get("timeout_seconds") or 0),
        lock_free=bool(body.get("lock_free", False)),
        cleanup_hooks=tuple(body.get("cleanup_hooks") or ()),
        env_by_profile={key: tuple(value) for key, value in sorted((body.get("env_by_profile") or {}).items())},
        skip_names=tuple(sorted(set(body.get("skip_names") or ()))),
        fail_fast=bool(body.get("fail_fast", True)),
        max_attempts=int(body.get("max_attempts", 1)),
        source=source,
    )


def _preset_dict(preset: Preset) -> dict[str, Any]:
    return {
        "command": preset.command,
        "workdir": preset.workdir,
        "timeout_seconds": preset.timeout_seconds,
        "lock_free": preset.lock_free,
        "cleanup_hooks": list(preset.cleanup_hooks),
        "env_by_profile": {key: list(value) for key, value in sorted(preset.env_by_profile.items())},
        "skip_names": list(preset.skip_names),
        "fail_fast": preset.fail_fast,
        "max_attempts": preset.max_attempts,
    }


def _check_skip_cycles(presets: Mapping[str, Preset]) -> None:
    visiting: dict[str, int] = {}
    stack: list[str] = []

    def visit(name: str) -> None:
        state = visiting.get(name, 0)
        if state == 2:
            return
        if state == 1:
            cycle = [*stack[stack.index(name) :], name]
            raise ContractError("MANIFEST_INVALID", f"skip_names cycle: {' -> '.join(cycle)}")
        visiting[name] = 1
        stack.append(name)
        for target in presets[name].skip_names:
            visit(target)
        stack.pop()
        visiting[name] = 2

    for name in sorted(presets):
        visit(name)


def _derive(presets: Mapping[str, Preset]) -> None:
    for name, preset in sorted(presets.items()):
        _require(name not in preset.skip_names, "MANIFEST_INVALID", f"preset {name!r} skips itself")
        unknown = [item for item in preset.skip_names if item not in presets]
        _require(not unknown, "PRESET_UNKNOWN", f"preset {name!r} skips undeclared {unknown}")
    _check_skip_cycles(presets)


def _read_json_bytes(path: Path) -> tuple[dict[str, Any], bytes]:
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError as exc:
        raise ContractError("MANIFEST_MISSING", str(path)) from exc
    except OSError as exc:
        raise ContractError("MANIFEST_INVALID", f"{path}: {exc}") from exc
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except ValueError as exc:
        raise ContractError("MANIFEST_INVALID", f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError("MANIFEST_INVALID", f"{path}: top level is not an object")
    return data, raw_bytes


def load_json(path: Path) -> dict[str, Any]:
    return _read_json_bytes(Path(path))[0]


def manifest_digest(host_bytes: bytes, overlay_bytes: bytes | None = None) -> str:
    """SHA-256 of the exact host manifest bytes, plus the overlay blob when one was merged."""
    if overlay_bytes is None:
        return "sha256:" + hashlib.sha256(host_bytes).hexdigest()
    digest = hashlib.sha256()
    digest.update(b"hermes-gate-manifest-v2\0")
    digest.update(len(host_bytes).to_bytes(8, "big"))
    digest.update(host_bytes)
    digest.update(len(overlay_bytes).to_bytes(8, "big"))
    digest.update(overlay_bytes)
    return "sha256:" + digest.hexdigest()


def _overlay_bytes(overlay: Overlay) -> bytes:
    if overlay.raw is not None:
        return bytes(overlay.raw)
    return json.dumps(overlay.data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def schema_path(kind: str) -> Path:
    name = SCHEMAS.get(kind)
    _require(name is not None, "MANIFEST_INVALID", f"unknown schema {kind!r}")
    return SCHEMA_DIR / str(name)


def load_schema(kind: str) -> dict[str, Any]:
    """Read a v2 schema that ships with this package (``orchestration`` or ``overlay``)."""
    return load_json(schema_path(kind))


def load_overlay(repo_root: Path, base_ref: str, board: str, *, timeout: float | None = None) -> Overlay | None:
    """Read ``<base_ref>:.hermes/presets/<board>.json`` from git, if the path exists at that commit.

    Only an absent path at a resolvable base ref means "no overlay"; an
    unresolvable ref or unreadable blob fails closed. ``timeout`` bounds each git call.
    """
    resolved = run_git(
        ["-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"], timeout=timeout
    )
    if resolved.returncode != 0:
        detail = resolved.stderr.decode("utf-8", errors="replace").strip()
        raise ContractError(
            "REF_UNRESOLVED",
            f"{repo_root}: base_ref {base_ref!r} does not resolve to a commit" + (f" ({detail})" if detail else ""),
        )
    commit = decode_output(resolved, code="REF_UNRESOLVED").stdout.strip()
    _require(bool(commit), "REF_UNRESOLVED", f"{repo_root}: base_ref {base_ref!r} did not resolve")
    spec = f"{base_ref}:.hermes/presets/{board}.json"
    relative = f".hermes/presets/{board}.json"
    listing = decode_output(
        run_git(
            ["-C", str(repo_root), "ls-tree", "--full-tree", "--name-only", commit, "--", relative], timeout=timeout
        ),
        code="MANIFEST_INVALID",
    )
    if listing.returncode != 0:
        detail = listing.stderr.strip() or f"exit {listing.returncode}"
        raise ContractError("MANIFEST_INVALID", f"overlay {spec}: {detail}")
    if not listing.stdout.strip():
        return None
    blob = run_git(["-C", str(repo_root), "cat-file", "blob", f"{commit}:{relative}"], timeout=timeout)
    if blob.returncode != 0:
        detail = blob.stderr.decode("utf-8", errors="replace").strip() or f"exit {blob.returncode}"
        raise ContractError("MANIFEST_INVALID", f"overlay {spec}: {detail}")
    raw_bytes = blob.stdout
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except ValueError as exc:
        raise ContractError("MANIFEST_INVALID", f"overlay {spec}: {exc}") from exc
    _require(isinstance(data, Mapping), "MANIFEST_INVALID", f"overlay {spec}: not an object")
    return Overlay(data=data, source=spec, raw=raw_bytes)


def load_manifest(path: Path | str, *, overlay: Mapping[str, Any] | Overlay | None = None) -> Manifest:
    """Validate a host manifest, merge an overlay, derive defaults; never writes."""
    manifest_path = Path(path)
    raw, host_bytes = _read_json_bytes(manifest_path)
    _unknown_keys(raw, HOST_KEYS, str(manifest_path))
    for key in REQUIRED:
        _require(key in raw, "MANIFEST_INVALID", f"missing {key}")
    version = raw["schema_version"]
    _require(_is_int(version) and version in SUPPORTED_VERSIONS, "MANIFEST_UNSUPPORTED_VERSION", str(version))
    board = raw["board_slug"]
    _require(isinstance(board, str) and bool(BOARD_SLUG.match(board)), "MANIFEST_INVALID", "board_slug")
    raw_root = raw["repo_root"]
    _require(isinstance(raw_root, str) and raw_root != "", "MANIFEST_INVALID", "repo_root must be absolute")
    repo_root = Path(raw_root)
    _require(repo_root.is_absolute(), "MANIFEST_INVALID", "repo_root must be absolute")
    _require(isinstance(raw["base_ref"], str) and raw["base_ref"].startswith("refs/"), "MANIFEST_INVALID", "base_ref")
    host_presets = raw["presets"]
    _require(isinstance(host_presets, Mapping), "MANIFEST_INVALID", "presets")

    presets: dict[str, Preset] = {}
    for name, body in host_presets.items():
        _validate_preset(name, body, overlay=False)
        presets[name] = _build_preset(name, body, source="host")

    overlay_used = False
    overlay_bytes: bytes | None = None
    if overlay is not None:
        spec = overlay if isinstance(overlay, Overlay) else Overlay(data=overlay)
        _require(isinstance(spec.data, Mapping), "MANIFEST_INVALID", f"overlay {spec.source}: not an object")
        _unknown_keys(spec.data, OVERLAY_KEYS, f"overlay {spec.source}")
        _require("presets" in spec.data, "MANIFEST_INVALID", f"overlay {spec.source}: missing presets")
        _require(isinstance(spec.data["presets"], Mapping), "MANIFEST_INVALID", f"overlay {spec.source} presets")
        _require(len(spec.data["presets"]) >= 1, "MANIFEST_INVALID", f"overlay {spec.source} presets is empty")
        for name, body in spec.data["presets"].items():
            _validate_preset(name, body, overlay=True)
            _require(
                name not in presets,
                "PRESET_CONFLICT",
                f"preset {name!r} is declared by {manifest_path} and by overlay {spec.source}",
            )
            presets[name] = _build_preset(name, body, source="overlay")
            overlay_used = True
        overlay_bytes = _overlay_bytes(spec)

    _require(len(presets) >= 1, "MANIFEST_INVALID", "no presets after merge")
    _derive(presets)

    worktree_dir = raw["worktree_dir"] if "worktree_dir" in raw else ".worktrees"
    _require(
        _relative_path_ok(worktree_dir),
        "MANIFEST_INVALID",
        "worktree_dir",
    )
    branch_prefix = raw["branch_prefix"] if "branch_prefix" in raw else "wt/"
    _require(
        isinstance(branch_prefix, str)
        and branch_prefix.strip() != ""
        and not branch_prefix.startswith("/")
        and ".." not in branch_prefix,
        "MANIFEST_INVALID",
        "branch_prefix",
    )
    project_id = raw["project_id"] if "project_id" in raw else ""
    _require(isinstance(project_id, str), "MANIFEST_INVALID", "project_id")
    integrate = raw["integrate"] if "integrate" in raw else {}
    _require(isinstance(integrate, Mapping), "MANIFEST_INVALID", "integrate")

    return Manifest(
        schema_version=2,
        board_slug=board,
        repo_root=repo_root,
        base_ref=str(raw["base_ref"]),
        presets=presets,
        project_id=str(project_id),
        worktree_dir=worktree_dir,
        branch_prefix=branch_prefix,
        integrate=dict(integrate),
        overlay_used=overlay_used,
        digest=manifest_digest(host_bytes, overlay_bytes),
    )
