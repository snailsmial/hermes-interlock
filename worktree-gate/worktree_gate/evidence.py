"""HMAC-SHA256 verification receipts (integrity only, not authenticity).

Receipt v2 is shaped after an in-toto Statement so other tooling can read it
without a parser for this repo. Exactly five top-level keys:

* ``predicateType`` - ``https://hermes-interlock.dev/worktree-gate/receipt/v2``.
* ``builder`` - ``{"id": "hermes-gate/<profile>", "keyid": "sha256:<hex>"}``.
  ``keyid`` is the SHA-256 of the host-shared key bytes, so a receipt names the
  key that signed it without carrying any part of that key.
* ``externalParameters`` - ``board``, ``task``, ``preset`` and ``checks`` (the
  preset names this receipt attests).
* ``resolvedDependencies`` - ``commit``, ``tree`` and ``manifest``.  ``manifest``
  is the SHA-256 of the exact host ``orchestration.json`` bytes; when the host
  enabled ``allow_repo_overlay`` and a repo overlay was merged, it is a
  domain-separated SHA-256 over the length-prefixed exact host bytes and exact
  overlay blob bytes at the board base ref.  Changing either byte stream
  changes the digest, so a receipt attests the manifest bytes and overlay blob
  that were loaded, never a branch.
* ``result`` - ``exitCode``, ``timedOut``, ``started``, ``ended``, ``recordedAt``,
  ``attempts`` (how many preset attempts ran before this verdict).

The HMAC-SHA256 signature covers the canonical JSON of all five keys, so it is
integrity, not authenticity: an agent running as the same OS user can read the
key and sign its own receipt. Real authentication needs a separate OS UID or the
OS keychain.

Key semantics: one host-shared key file, ``<state_dir>/receipt.key``, created
0600 by ``keygen`` and never overwritten, because a silent overwrite invalidates
every receipt on the host. Every profile reads that one key. A receipt whose
``builder.keyid`` is not the current key's ``keyid`` is rejected with
``EVIDENCE_FOREIGN_KEY`` - a different failure from a tampered payload
(``RECEIPT_INVALID``).

Legacy: a v1 receipt (the pre-v2 flat shape, no ``predicateType``) is rejected
unless the reader passes ``allow_legacy``, i.e. the documented
``--allow-v1-receipt`` flag. A v1 receipt carries no ``keyid``, so it is checked
by HMAC alone and cannot tell a foreign signer from a tamper; never enable the
flag for new evidence.

Evidence directories: the verify runner publishes into ``<state_dir>/receipts``,
and each profile may keep its own under
``<hermes_root>/profiles/<name>/evidence``. Both are optional to a reader.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import _platform
from .errors import ContractError
from .manifest import BOARD_SLUG, PRESET_NAME
from .worktrees import validate_task

KEY_MIN_BYTES = 32
KEY_MODE = 0o600
RECEIPT_KEY_NAME = "receipt.key"
PREDICATE_TYPE_V2 = "https://hermes-interlock.dev/worktree-gate/receipt/v2"
V2_KEYS = ("predicateType", "builder", "externalParameters", "resolvedDependencies", "result")
LEGACY_FLAG = "--allow-v1-receipt"
PROFILE_EVIDENCE_SUBDIR = "evidence"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_KEYID = re.compile(r"sha256:[0-9a-f]{64}")


def keyid(key: bytes) -> str:
    """Stable identifier for a receipt key: the digest, never part of the key."""
    return "sha256:" + hashlib.sha256(key).hexdigest()


def validate_key(path: str | Path, *, forbidden_roots: tuple[Path, ...] = ()) -> bytes:
    """Read a receipt key, refusing anything an agent could have planted."""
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


def keygen(out: str | Path, *, force: bool = False) -> Path:
    """Create a 0600 key; never overwrite, a silent overwrite invalidates every receipt."""
    path = Path(out).expanduser()
    if path.exists() and not force:
        raise ContractError("RECEIPT_KEY_UNAVAILABLE", f"{path} already exists; refusing to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, KEY_MODE)
    try:
        _platform.restrict_key(path)
        os.write(fd, secrets.token_bytes(KEY_MIN_BYTES))
    finally:
        os.close(fd)
    return path


def canonical(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign(key: bytes, payload: Mapping[str, Any]) -> str:
    return hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()


def _hex_signature(signature: Any) -> str:
    """The canonical lowercase hex signature, or ``""`` when it is not 64 hex chars."""
    if not isinstance(signature, str):
        return ""
    candidate = signature.strip().lower()
    return candidate if candidate.isascii() and _HEX64.fullmatch(candidate) else ""


def verify(key: bytes, payload: Mapping[str, Any], signature: str) -> bool:
    candidate = _hex_signature(signature)
    if not candidate:
        return False
    return hmac.compare_digest(sign(key, payload).encode("ascii"), candidate.encode("ascii"))


def build_receipt(
    *,
    key: bytes,
    board: str,
    task: str,
    preset: str,
    checks: tuple[str, ...] | list[str],
    commit: str,
    tree: str,
    manifest_digest: str,
    exit_code: int,
    timed_out: bool,
    started: float,
    ended: float,
    runner: str,
    attempts: int = 1,
) -> dict[str, Any]:
    """Build the v2 payload the verification process signs for one preset run."""
    return {
        "predicateType": PREDICATE_TYPE_V2,
        "builder": {"id": f"hermes-gate/{runner}", "keyid": keyid(key)},
        "externalParameters": {
            "board": board,
            "task": task,
            "preset": preset,
            "checks": sorted({str(name) for name in checks} or {preset}),
        },
        "resolvedDependencies": {"commit": commit, "tree": tree, "manifest": manifest_digest},
        "result": {
            "exitCode": int(exit_code),
            "timedOut": bool(timed_out),
            "started": round(started, 3),
            "ended": round(ended, 3),
            "recordedAt": round(time.time(), 3),
            "attempts": int(attempts),
        },
    }


def build_legacy_receipt(
    *, board: str, task: str, head: str, preset: str, exit_code: int, started: float, ended: float, runner: str
) -> dict[str, Any]:
    """The pre-v2 flat shape, kept so the legacy reader path stays testable."""
    return {
        "board": board,
        "task": task,
        "head": head,
        "preset": preset,
        "exit_code": exit_code,
        "started": round(started, 3),
        "ended": round(ended, 3),
        "runner": runner,
        "recorded_at": round(time.time(), 3),
    }


def receipt_version(receipt: Mapping[str, Any]) -> int:
    """2 for the in-toto-shaped payload, 1 for the flat legacy payload."""
    predicate = receipt.get("predicateType")
    if predicate == PREDICATE_TYPE_V2:
        return 2
    if predicate is not None:
        raise ContractError("RECEIPT_INVALID", f"unsupported predicateType {predicate!r}")
    if "head" in receipt and "preset" in receipt:
        return 1
    raise ContractError("RECEIPT_INVALID", "unknown receipt shape")


def describe(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten the identity of a receipt, tolerating the legacy shape."""
    params = receipt.get("externalParameters")
    params = params if isinstance(params, Mapping) else {}
    deps = receipt.get("resolvedDependencies")
    deps = deps if isinstance(deps, Mapping) else {}
    result = receipt.get("result")
    result = result if isinstance(result, Mapping) else {}
    raw_checks = params.get("checks")
    if isinstance(raw_checks, str):
        checks: tuple[Any, ...] = (raw_checks,)
    elif isinstance(raw_checks, (list, tuple, set, frozenset)):
        checks = tuple(raw_checks)
    else:
        checks = ()
    return {
        "board": str(params.get("board", receipt.get("board", ""))),
        "task": str(params.get("task", receipt.get("task", ""))),
        "preset": str(params.get("preset", receipt.get("preset", ""))),
        "checks": [str(item) for item in checks],
        "commit": str(deps.get("commit", receipt.get("head", ""))),
        "tree": str(deps.get("tree", "")),
        "manifest": str(deps.get("manifest", "")),
        "exit_code": result.get("exitCode", receipt.get("exit_code")),
        "timed_out": bool(result.get("timedOut", False)),
        "recorded_at": result.get("recordedAt", receipt.get("recorded_at")),
    }


def _recency(item: Mapping[str, Any]) -> tuple[float, str]:
    raw = item.get("recorded_at")
    stamp = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else float("-inf")
    return (-stamp, str(item.get("path", "")))


def deciding_receipt(
    items: Iterable[Mapping[str, Any]], preset: str, *, manifest: str, tree: str
) -> Mapping[str, Any] | None:
    """The newest described receipt of ``preset`` for this manifest and tree; it alone decides."""
    candidates = [
        item
        for item in items
        if item["preset"] == preset
        and (item.get("version") == 1 or (item.get("manifest") == manifest and (not tree or item.get("tree") == tree)))
    ]
    return min(candidates, key=_recency) if candidates else None


def passes(item: Mapping[str, Any]) -> bool:
    return item["exit_code"] == 0 and not item.get("timed_out")


def check_receipt(
    receipt: Mapping[str, Any],
    signature: str,
    key: bytes,
    *,
    allow_legacy: bool = False,
    path: Path | str | None = None,
) -> int:
    """Verify one receipt against the current key; return its version."""
    where = str(path) if path is not None else "receipt"
    version = receipt_version(receipt)
    if version == 1:
        if not allow_legacy:
            raise ContractError("EVIDENCE_LEGACY", f"{where}: v1 receipt requires {LEGACY_FLAG}")
    else:
        missing = [name for name in V2_KEYS if name not in receipt]
        if missing:
            raise ContractError("RECEIPT_INVALID", f"{where}: missing {missing}")
        if not all(
            isinstance(receipt[name], Mapping) for name in ("externalParameters", "resolvedDependencies", "result")
        ):
            raise ContractError("RECEIPT_INVALID", f"{where}: v2 sections must be objects")
        builder = receipt["builder"]
        if not isinstance(builder, Mapping) or not all(isinstance(builder.get(f), str) for f in ("id", "keyid")):
            raise ContractError("RECEIPT_INVALID", f"{where}: builder needs id and keyid")
        if not builder["keyid"].isascii() or not _KEYID.fullmatch(builder["keyid"]):
            raise ContractError("RECEIPT_INVALID", f"{where}: builder.keyid must be sha256:<64 hex>")
        params = receipt["externalParameters"]
        checks = params.get("checks", [])
        if not isinstance(checks, list) or not all(isinstance(item, str) for item in checks):
            raise ContractError("RECEIPT_INVALID", f"{where}: externalParameters.checks must be a list of names")
        deps = receipt["resolvedDependencies"]
        if not all(isinstance(deps.get(name), str) for name in ("commit", "tree", "manifest")):
            raise ContractError("RECEIPT_INVALID", f"{where}: resolvedDependencies needs commit, tree and manifest")
        result = receipt["result"]
        exit_code = result.get("exitCode")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            raise ContractError("RECEIPT_INVALID", f"{where}: result.exitCode must be an integer")
        if "timedOut" in result and not isinstance(result["timedOut"], bool):
            raise ContractError("RECEIPT_INVALID", f"{where}: result.timedOut must be a boolean")
        current = keyid(key)
        if not hmac.compare_digest(builder["keyid"].encode("ascii"), current.encode("ascii")):
            raise ContractError("EVIDENCE_FOREIGN_KEY", f"{where}: signed by {builder['keyid']}, current key {current}")
    if not _hex_signature(signature):
        raise ContractError("RECEIPT_INVALID", f"{where}: signature must be 64 hex chars")
    if not verify(key, receipt, signature):
        raise ContractError("RECEIPT_INVALID", f"{where}: signature does not match the payload")
    return version


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so the rename itself survives a power loss."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:  # pragma: no cover - platform without directory FDs
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - some filesystems refuse fsync on dirs
        pass
    finally:
        os.close(fd)


def write_receipt(receipts_dir: Path, receipt: Mapping[str, Any], signature: str) -> Path:
    """Atomically store one receipt; the file name is derived from its own payload."""
    fields = describe(receipt)
    board = fields["board"]
    task = fields["task"]
    preset_name = fields["preset"]
    head_short = fields["commit"][:12]
    if not BOARD_SLUG.match(board or ""):
        raise ContractError("MANIFEST_INVALID", f"board_slug {board!r}")
    validate_task(task)
    # security: the reserved `_review` preset is internal; the manifest grammar cannot produce it
    if preset_name != "_review" and not PRESET_NAME.match(preset_name):
        raise ContractError("PRESET_UNKNOWN", preset_name)
    if "/" in head_short or "\\" in head_short or ".." in head_short:
        raise ContractError("RECEIPT_INVALID", "unsafe head in receipt")
    receipts_dir = Path(receipts_dir).resolve()
    receipts_dir.mkdir(parents=True, exist_ok=True)
    target = receipts_dir / f"{board}--{task}--{head_short}--{preset_name}.json"
    # security: ensure interpolated filename cannot escape receipts_dir
    if target.resolve().parent != receipts_dir:
        raise ContractError("RECEIPT_INVALID", str(target))
    body = {"receipt": dict(receipt), "signature": signature}
    payload = json.dumps(body, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=receipts_dir, prefix=f".{target.stem}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        _fsync_dir(receipts_dir)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def read_receipt(path: Path) -> tuple[dict[str, Any], str]:
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("RECEIPT_INVALID", f"{path}: {exc}") from exc
    if not isinstance(body, dict) or "receipt" not in body or "signature" not in body:
        raise ContractError("RECEIPT_INVALID", f"{path}: malformed")
    if not isinstance(body["receipt"], Mapping):
        raise ContractError("RECEIPT_INVALID", f"{path}: receipt is not an object")
    signature = body["signature"]
    if not isinstance(signature, str) or not signature.strip():
        raise ContractError("RECEIPT_INVALID", f"{path}: signature must be a non-empty string")
    return dict(body["receipt"]), signature


def read_receipts(directory: Path) -> tuple[Path, ...]:
    """Every published receipt in one directory, sorted; a missing dir is empty."""
    path = Path(directory)
    if not path.is_dir():
        return ()
    return tuple(sorted(item for item in path.glob("*.json") if item.is_file()))


def profile_evidence_dirs(root: Path) -> tuple[Path, ...]:
    """``<hermes_root>/profiles/<name>/evidence`` for every profile that has one."""
    profiles = Path(root) / "profiles"
    if not profiles.is_dir():
        return ()
    found = [child / PROFILE_EVIDENCE_SUBDIR for child in profiles.iterdir() if not child.name.startswith(".")]
    return tuple(sorted(path for path in found if path.is_dir()))
