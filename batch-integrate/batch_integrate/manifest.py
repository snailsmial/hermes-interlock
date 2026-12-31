"""The board manifest as batch-integrate reads it.

Modules in this repository may not import one another, so this is a read-only
view of ``orchestration.json``: the facts the runner and the PR gate need, and
nothing that would let a repo-authored file widen host privileges.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitcmd
from .errors import ContractError

REQUIRED = ("schema_version", "board_slug", "repo_root", "base_ref", "presets")
SUPPORTED_VERSIONS = (1, 2)
RELATIVE_PATH = re.compile(r"^(?!/)(?!(.*/)?\.\.(/|$)).+$")
BOARD_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PRESET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PR_METADATA_KEY = "pr_metadata"
INTEGRATE_KEY = "integrate"
WORKTREE_KEY = "worktree"
OVERLAY_RELATIVE = ".hermes/presets/{slug}.json"

PRESET_KEYS = {
    "command",
    "workdir",
    "timeout_seconds",
    "env_by_profile",
    "cleanup_hooks",
    "lock_free",
    "skip_names",
    "fail_fast",
    "max_attempts",
}
OVERLAY_PRESET_KEYS = {"command", "workdir", "timeout_seconds"}
OVERLAY_TOP_KEYS = {"presets"}


@dataclass(frozen=True)
class Preset:
    """One declared verification command."""

    name: str
    command: str
    workdir: str = ""
    timeout_seconds: int = 0
    env_by_profile: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    cleanup_hooks: tuple[str, ...] = ()
    lock_free: bool = False
    skip_names: tuple[str, ...] = ()
    fail_fast: bool = True
    max_attempts: int = 1
    source: str = "board"


@dataclass(frozen=True)
class BoardManifest:
    """A validated board manifest and the PR block it declares."""

    path: Path
    slug: str
    repo_root: Path
    base_ref: str
    presets: Mapping[str, Preset]
    pr_metadata: Mapping[str, Any]


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise ContractError("MANIFEST_INVALID", detail)


def _read(path: Path) -> dict[str, Any]:
    source = Path(path)
    if source.is_dir():
        raise ContractError("MANIFEST_INVALID", f"{source}: is a directory")
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ContractError("MANIFEST_MISSING", str(source)) from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ContractError("MANIFEST_INVALID", f"{source}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ContractError("MANIFEST_INVALID", f"{source}: not an object")
    return raw


def _string_tuple(value: Any, detail: str) -> tuple[str, ...]:
    _require(isinstance(value, list), detail)
    _require(all(isinstance(item, str) and item for item in value), detail)
    return tuple(value)


def _env_by_profile(value: Any, detail: str) -> dict[str, tuple[str, ...]]:
    if value is None:
        return {}
    _require(isinstance(value, Mapping), detail)
    result: dict[str, tuple[str, ...]] = {}
    for profile, names in value.items():
        _require(isinstance(profile, str) and bool(profile), detail)
        result[profile] = _string_tuple(names, detail)
    return result


def _preset(name: str, body: Any, *, overlay: bool = False) -> Preset:
    _require(isinstance(name, str) and bool(PRESET_NAME.match(name)), f"preset name {name!r}")
    _require(isinstance(body, Mapping), f"preset {name!r} is not an object")
    unknown = sorted(set(body) - PRESET_KEYS)
    if unknown:
        raise ContractError("MANIFEST_UNKNOWN_KEY", f"preset {name!r}: {', '.join(unknown)}")
    if overlay:
        forbidden = sorted(set(body) - OVERLAY_PRESET_KEYS)
        if forbidden:
            raise ContractError("OVERLAY_FORBIDDEN", f"preset {name!r}: {', '.join(forbidden)}")
    command = body.get("command")
    _require(isinstance(command, str) and command.strip() != "", f"preset {name!r} command")
    workdir = body.get("workdir")
    if workdir is not None:
        _require(isinstance(workdir, str), f"preset {name!r} workdir")
        if workdir != "":
            _require(bool(RELATIVE_PATH.match(workdir)), f"preset {name!r} workdir")
    timeout = body.get("timeout_seconds")
    if timeout is not None:
        _require(
            isinstance(timeout, int) and not isinstance(timeout, bool) and (timeout == 0 or 10 <= timeout <= 7200),
            f"preset {name!r} timeout_seconds",
        )
    lock_free = body.get("lock_free", False)
    _require(isinstance(lock_free, bool), f"preset {name!r} lock_free")
    fail_fast = body.get("fail_fast", True)
    _require(isinstance(fail_fast, bool), f"preset {name!r} fail_fast")
    attempts = body.get("max_attempts", 1)
    _require(
        isinstance(attempts, int) and not isinstance(attempts, bool) and 1 <= attempts <= 10,
        f"preset {name!r} max_attempts",
    )
    hooks = body.get("cleanup_hooks")
    cleanup = () if hooks is None else _string_tuple(hooks, f"preset {name!r} cleanup_hooks")
    skip = body.get("skip_names")
    skip_names = () if skip is None else _string_tuple(skip, f"preset {name!r} skip_names")
    if skip_names:
        _require(all(PRESET_NAME.match(item) for item in skip_names), f"preset {name!r} skip_names")
        _require(len(set(skip_names)) == len(skip_names), f"preset {name!r} duplicate skip_names")
    return Preset(
        name=name,
        command=str(command),
        workdir=str(workdir or ""),
        timeout_seconds=int(timeout or 0),
        env_by_profile=_env_by_profile(body.get("env_by_profile"), f"preset {name!r} env_by_profile"),
        cleanup_hooks=cleanup,
        lock_free=lock_free,
        skip_names=skip_names,
        fail_fast=fail_fast,
        max_attempts=attempts,
        source="overlay" if overlay else "board",
    )


def _validate_pr_metadata(block: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(block)
    if "base_ref" in result:
        _require(isinstance(result["base_ref"], str) and result["base_ref"].startswith("refs/"), "pr_metadata.base_ref")
    if "labels" in result:
        _require(
            isinstance(result["labels"], list) and all(isinstance(label, str) and label for label in result["labels"]),
            "pr_metadata.labels",
        )
    if "required_sections" in result:
        result["required_sections"] = list(_string_tuple(result["required_sections"], "pr_metadata.required_sections"))
    if "title_max_length" in result:
        value = result["title_max_length"]
        _require(
            isinstance(value, int) and not isinstance(value, bool) and value >= 1,
            "pr_metadata.title_max_length",
        )
    if "draft" in result:
        _require(isinstance(result["draft"], bool), "pr_metadata.draft")
    return result


def _nested_pr_metadata(raw: Mapping[str, Any], parent_key: str) -> dict[str, Any]:
    parent = raw.get(parent_key)
    if parent is None:
        return {}
    _require(isinstance(parent, Mapping), f"{parent_key} is not an object")
    block = parent.get(PR_METADATA_KEY)
    if block is None:
        return {}
    _require(isinstance(block, Mapping), f"{parent_key}.{PR_METADATA_KEY} is not an object")
    return _validate_pr_metadata(block)


def _pr_metadata(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    """``integrate.pr_metadata`` is the schema-valid block; legacy aliases fill gaps."""
    merged = _nested_pr_metadata(raw, WORKTREE_KEY)
    top = raw.get(PR_METADATA_KEY)
    if top is not None:
        _require(isinstance(top, Mapping), f"{PR_METADATA_KEY} is not an object")
        merged.update(_validate_pr_metadata(top))
    merged.update(_nested_pr_metadata(raw, INTEGRATE_KEY))
    return merged


def _apply_overlay(presets: dict[str, Preset], overlay: Mapping[str, Any]) -> None:
    _require(isinstance(overlay, Mapping), "overlay is not an object")
    unknown = sorted(set(overlay) - OVERLAY_TOP_KEYS)
    if unknown:
        raise ContractError("MANIFEST_UNKNOWN_KEY", f"overlay: {', '.join(unknown)}")
    declared = overlay.get("presets")
    _require(isinstance(declared, Mapping), "overlay.presets is not an object")
    for name, body in declared.items():
        _require(isinstance(name, str) and bool(name), "overlay preset name")
        if name in presets:
            raise ContractError("PRESET_CONFLICT", f"{name}: declared in both host manifest and repo overlay")
        presets[name] = _preset(name, body, overlay=True)


def _derive(presets: Mapping[str, Preset]) -> None:
    for name, preset in sorted(presets.items()):
        _require(name not in preset.skip_names, f"preset {name!r} skips itself")
        unknown = [item for item in preset.skip_names if item not in presets]
        if unknown:
            raise ContractError("PRESET_UNKNOWN", f"preset {name!r} skips undeclared {unknown}")


def load(path: str | Path, *, overlay: Mapping[str, Any] | None = None) -> BoardManifest:
    """Validate one board manifest and materialize what the PR gate needs."""
    source = Path(path)
    raw = _read(source)
    for key in REQUIRED:
        _require(key in raw, f"missing {key}")
    version = raw["schema_version"]
    if isinstance(version, bool) or version not in SUPPORTED_VERSIONS:
        raise ContractError("MANIFEST_UNSUPPORTED_VERSION", str(version))
    slug = raw["board_slug"]
    _require(isinstance(slug, str) and bool(BOARD_SLUG.match(slug)), "board_slug")
    repo_root = Path(str(raw["repo_root"]))
    _require(repo_root.is_absolute(), "repo_root must be absolute")
    repo_root = repo_root.resolve()
    base_ref = raw["base_ref"]
    _require(
        isinstance(base_ref, str) and base_ref.startswith("refs/") and base_ref != "refs/",
        "base_ref must start with refs/",
    )
    declared = raw["presets"]
    _require(isinstance(declared, Mapping) and len(declared) >= 1, "no presets declared")
    presets = {str(name): _preset(str(name), body) for name, body in declared.items()}
    if overlay is not None:
        _apply_overlay(presets, overlay)
    _derive(presets)
    return BoardManifest(
        path=source,
        slug=slug,
        repo_root=repo_root,
        base_ref=base_ref,
        presets=presets,
        pr_metadata=_pr_metadata(raw),
    )


def repo_overlay(board: BoardManifest) -> Mapping[str, Any] | None:
    """Read ``.hermes/presets/<slug>.json`` at ``base_ref``; absent is ``None``."""
    relative = OVERLAY_RELATIVE.format(slug=board.slug)
    code, output = gitcmd.try_run(board.repo_root, "show", f"{board.base_ref}:{relative}")
    if code != 0:
        return None
    try:
        raw = json.loads(output)
    except ValueError as exc:
        raise ContractError("MANIFEST_INVALID", f"{relative} at {board.base_ref}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ContractError("MANIFEST_INVALID", f"{relative} at {board.base_ref}: not an object")
    return raw


def overlay_blob_bytes(board: BoardManifest) -> bytes | None:
    """Exact git blob bytes of ``<base_ref>:.hermes/presets/<slug>.json``, if present.

    Mirrors worktree-gate's overlay lookup: no JSON re-serialization and no
    newline translation, because the receipt's manifest digest covers the blob.
    """
    code, stdout, stderr = gitcmd.try_run_bytes(
        board.repo_root, "rev-parse", "--verify", "--quiet", f"{board.base_ref}^{{commit}}"
    )
    if code != 0:
        detail = stderr or f"exit {code}"
        raise ContractError(
            "REF_UNRESOLVED",
            f"{board.repo_root}: base_ref {board.base_ref!r} does not resolve to a commit ({detail})",
        )
    try:
        commit = stdout.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ContractError("REF_UNRESOLVED", f"{board.repo_root}: base_ref resolution is not UTF-8") from exc
    if not commit:
        raise ContractError(
            "REF_UNRESOLVED", f"{board.repo_root}: base_ref {board.base_ref!r} did not resolve"
        )
    relative = OVERLAY_RELATIVE.format(slug=board.slug)
    code, listing, stderr = gitcmd.try_run_bytes(
        board.repo_root, "ls-tree", "--full-tree", "--name-only", commit, "--", relative
    )
    if code != 0:
        detail = stderr or f"exit {code}"
        raise ContractError("MANIFEST_INVALID", f"overlay {board.base_ref}:{relative}: {detail}")
    if not listing.strip():
        return None
    code, blob, stderr = gitcmd.try_run_bytes(
        board.repo_root, "cat-file", "blob", f"{commit}:{relative}"
    )
    if code != 0:
        detail = stderr or f"exit {code}"
        raise ContractError("MANIFEST_INVALID", f"overlay {board.base_ref}:{relative}: {detail}")
    return blob


def load_board(board: str, root: Path | None = None, *, settings: Any | None = None) -> BoardManifest:
    """Load ``<hermes_root>/kanban/boards/<board>/orchestration.json`` and its optional overlay."""
    from . import config

    path = config.board_manifest_path(board, root)
    loaded = load(path)
    if loaded.slug != board:
        raise ContractError(
            "MANIFEST_INVALID", f"{path}: board_slug {loaded.slug!r} does not match board directory {board!r}"
        )
    if settings is not None and settings.allow_repo_overlay:
        overlay = repo_overlay(loaded)
        if overlay is not None:
            presets = dict(loaded.presets)
            _apply_overlay(presets, overlay)
            _derive(presets)
            loaded = BoardManifest(
                path=loaded.path,
                slug=loaded.slug,
                repo_root=loaded.repo_root,
                base_ref=loaded.base_ref,
                presets=presets,
                pr_metadata=loaded.pr_metadata,
            )
    return loaded
