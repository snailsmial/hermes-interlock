"""Read ``worktree-gate`` receipts as evidence; this module never signs one.

Receipt v2 is the in-toto/SLSA-named payload the verification process writes:
``predicateType``, ``builder``, ``externalParameters``, ``resolvedDependencies``
and ``result``, with one HMAC-SHA256 signature over the canonical JSON of all
five keys. ``builder.keyid`` is the digest of the host-shared key file, so a
receipt signed by another key fails as ``EVIDENCE_FOREIGN_KEY`` and a tampered
payload fails as ``RECEIPT_INVALID``.

A v1 receipt (the flat pre-v2 shape) predates this evidence path. It is reported
as ``EVIDENCE_LEGACY`` rather than trusted, which is what makes a PR body able
to say it is on the fallback path instead of claiming a verification it cannot
show. Nothing here imports ``worktree_gate``: plugins in this repository are
independently installable, so the receipt shape is part of the contract.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import _platform, config
from .errors import ContractError

PREDICATE_TYPE_V2 = "https://hermes-interlock.dev/worktree-gate/receipt/v2"
V2_KEYS = ("predicateType", "builder", "externalParameters", "resolvedDependencies", "result")
LEGACY_FLAG = "--allow-v1-receipt"
RECEIPT_KEY_NAME = "receipt.key"
KEY_MIN_BYTES = 32
PROFILE_EVIDENCE_SUBDIR = "evidence"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_KEYID = re.compile(r"sha256:[0-9a-f]{64}")


def _hex_signature(signature: Any) -> str:
    if not isinstance(signature, str):
        return ""
    candidate = signature.strip().lower()
    return candidate if candidate.isascii() and _HEX64.fullmatch(candidate) else ""


@dataclass(frozen=True)
class Receipt:
    """One receipt file, flattened to the facts a PR body may cite."""

    path: Path
    version: int
    board: str
    task: str
    preset: str
    checks: tuple[str, ...]
    commit: str
    exit_code: int | None
    keyid: str
    verified: bool
    error: str = ""
    manifest: str = ""
    tree: str = ""
    timed_out: bool = False
    recorded_at: float | None = None


def keyid(key: bytes) -> str:
    return "sha256:" + hashlib.sha256(key).digest().hex()


def canonical(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def validate_key(path: str | Path, *, forbidden_roots: tuple[Path, ...] = ()) -> bytes:
    """Read the host-shared key, refusing anything another process could have planted."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise ContractError("RECEIPT_KEY_UNAVAILABLE", "key path must be absolute")
    if candidate.is_symlink() or not candidate.is_file():
        raise ContractError("RECEIPT_KEY_UNAVAILABLE", "key must be a regular file, not a symlink")
    resolved = candidate.resolve()
    for root in forbidden_roots:
        try:
            resolved.relative_to(Path(root).resolve())
        except ValueError:
            continue
        raise ContractError("RECEIPT_KEY_UNAVAILABLE", f"key must live outside {root}")
    if not _platform.key_permissions_ok(candidate):
        raise ContractError("RECEIPT_KEY_UNAVAILABLE", _platform.key_permission_detail())
    key = candidate.read_bytes()
    if len(key) < KEY_MIN_BYTES:
        raise ContractError("RECEIPT_KEY_UNAVAILABLE", f"key must be at least {KEY_MIN_BYTES} bytes")
    return key


def key_path(settings: config.Settings) -> Path:
    """The configured key file, else the one ``hermes gate keygen`` writes."""
    configured = (settings.evidence_key_file or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(settings.state_dir) / RECEIPT_KEY_NAME


def evidence_dirs(
    *,
    explicit: Sequence[str | Path] = (),
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
    settings: config.Settings | None = None,
) -> tuple[Path, ...]:
    """Every directory this host can reasonably hold receipts in, deduped.

    Explicit flags first, then ``HERMES_EVIDENCE_DIR``, then each profile's own
    ``evidence`` directory, then the verify runner's ``<state_dir>/receipts``.
    Missing directories are simply absent from the result.
    """
    source = os.environ if env is None else env
    settings = settings or config.Settings()
    candidates: list[Path] = [Path(item).expanduser() for item in explicit]
    from_env = (source.get("HERMES_EVIDENCE_DIR") or "").strip()
    if from_env:
        candidates.append(Path(from_env).expanduser())
    profiles = (root or config.hermes_root()) / "profiles"
    if profiles.is_dir():
        candidates.extend(
            child / PROFILE_EVIDENCE_SUBDIR for child in profiles.iterdir() if not child.name.startswith(".")
        )
    candidates.append(Path(settings.state_dir) / "receipts")
    seen: dict[Path, None] = {}
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_dir():
            seen.setdefault(resolved, None)
    return tuple(seen)


def receipt_version(receipt: Mapping[str, Any]) -> int:
    predicate = receipt.get("predicateType")
    if predicate == PREDICATE_TYPE_V2:
        return 2
    if predicate is not None:
        raise ContractError("RECEIPT_INVALID", f"unsupported predicateType {predicate!r}")
    if "head" in receipt and "preset" in receipt:
        return 1
    raise ContractError("RECEIPT_INVALID", "unknown receipt shape")


def _describe(receipt: Mapping[str, Any]) -> dict[str, Any]:
    params = receipt.get("externalParameters")
    params = params if isinstance(params, Mapping) else {}
    deps = receipt.get("resolvedDependencies")
    deps = deps if isinstance(deps, Mapping) else {}
    result = receipt.get("result")
    result = result if isinstance(result, Mapping) else {}
    checks = params.get("checks") or ()
    if isinstance(checks, str):
        checks = (checks,)
    builder = receipt.get("builder")
    builder = builder if isinstance(builder, Mapping) else {}
    recorded = result.get("recordedAt", receipt.get("recorded_at"))
    recorded_at = float(recorded) if isinstance(recorded, (int, float)) and not isinstance(recorded, bool) else None
    return {
        "board": str(params.get("board", receipt.get("board", ""))),
        "task": str(params.get("task", receipt.get("task", ""))),
        "preset": str(params.get("preset", receipt.get("preset", ""))),
        "checks": tuple(str(item) for item in checks),
        "commit": str(deps.get("commit", receipt.get("head", ""))),
        "exit_code": result.get("exitCode", receipt.get("exit_code")),
        "keyid": str(builder.get("keyid", "")),
        "manifest": deps.get("manifest") if isinstance(deps.get("manifest"), str) else "",
        "tree": deps.get("tree") if isinstance(deps.get("tree"), str) else "",
        "timed_out": result.get("timedOut") is True,
        "recorded_at": recorded_at,
    }


def _unverified(path: Path, code: str) -> Receipt:
    return Receipt(
        path=path,
        version=0,
        board="",
        task="",
        preset="",
        checks=(),
        commit="",
        exit_code=None,
        keyid="",
        verified=False,
        error=code,
    )


def read(path: str | Path, *, key: bytes | None = None, allow_legacy: bool = False) -> Receipt:
    """Verify one receipt file and keep its facts whether or not it verified."""
    where = Path(path)
    try:
        body = json.loads(where.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _unverified(where, "RECEIPT_INVALID")
    if not isinstance(body, dict) or not isinstance(body.get("receipt"), Mapping) or "signature" not in body:
        return _unverified(where, "RECEIPT_INVALID")
    receipt = dict(body["receipt"])
    signature = str(body["signature"])
    try:
        version = receipt_version(receipt)
    except ContractError:
        return _unverified(where, "RECEIPT_INVALID")
    facts = _describe(receipt)
    found = Receipt(path=where, version=version, verified=False, **facts)
    if key is None:
        return replace(found, error="RECEIPT_KEY_UNAVAILABLE")
    if version == 1:
        if not allow_legacy:
            return replace(found, error="EVIDENCE_LEGACY")
    else:
        missing = [name for name in V2_KEYS if name not in receipt]
        if missing:
            return replace(found, error="RECEIPT_INVALID")
        if not all(value for value in (found.board, found.task, found.preset, found.commit)) or not found.keyid:
            return replace(found, error="RECEIPT_INVALID")
        deps = receipt.get("resolvedDependencies")
        deps = deps if isinstance(deps, Mapping) else {}
        result = receipt.get("result")
        result = result if isinstance(result, Mapping) else {}
        params = receipt.get("externalParameters")
        checks = params.get("checks") if isinstance(params, Mapping) else None
        if (
            not isinstance(deps.get("manifest"), str)
            or not deps.get("manifest")
            or not isinstance(deps.get("tree"), str)
            or not deps.get("tree")
            or not isinstance(checks, list)
            or not all(isinstance(item, str) for item in checks)
            or not isinstance(result.get("exitCode"), int)
            or isinstance(result.get("exitCode"), bool)
            or ("timedOut" in result and not isinstance(result.get("timedOut"), bool))
            or not isinstance(result.get("recordedAt"), (int, float))
            or isinstance(result.get("recordedAt"), bool)
        ):
            return replace(found, error="RECEIPT_INVALID")
        if not found.keyid.isascii() or not _KEYID.fullmatch(found.keyid):
            return replace(found, error="RECEIPT_INVALID")
        if not hmac.compare_digest(found.keyid.encode("ascii"), keyid(key).encode("ascii")):
            return replace(found, error="EVIDENCE_FOREIGN_KEY")
    candidate = _hex_signature(signature)
    if not candidate:
        return replace(found, error="RECEIPT_INVALID")
    expected = hmac.new(key, canonical(receipt), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode("ascii"), candidate.encode("ascii")):
        return replace(found, error="RECEIPT_INVALID")
    return replace(found, verified=True, error="")


def collect(
    directories: Sequence[str | Path],
    *,
    key: bytes | None = None,
    allow_legacy: bool = False,
) -> tuple[Receipt, ...]:
    """Every receipt in every given directory, deduped by resolved path."""
    seen: dict[Path, Receipt] = {}
    for directory in directories:
        path = Path(directory)
        if not path.is_dir():
            continue
        for item in sorted(path.glob("*.json")):
            if not item.is_file():
                continue
            resolved = item.resolve()
            if resolved in seen:
                continue
            seen[resolved] = read(resolved, key=key, allow_legacy=allow_legacy)
    return tuple(seen[resolved] for resolved in sorted(seen))


def for_commit(
    chain: Sequence[Receipt],
    commit: str,
    *,
    board: str | None = None,
    require_pass: bool = True,
    manifest: str | None = None,
    tree: str | None = None,
) -> tuple[Receipt, ...]:
    """Verified receipts matching this commit (and board when given); passing ones by default."""
    return tuple(
        item
        for item in chain
        if item.verified
        and item.commit == commit
        and (board is None or item.board == board)
        and (not require_pass or (item.exit_code == 0 and not item.timed_out))
        and (manifest is None or item.manifest == manifest)
        and (tree is None or item.tree == tree)
    )
