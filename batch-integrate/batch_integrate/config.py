"""Host-wide settings and board paths for batch-integrate.

Nothing here is profile-scoped: the integration worktree and the receipt
evidence it cites are shared by every profile on the host, exactly like the
``worktree-gate`` state directory it reads.  ``worktree-gate.yaml`` is read as
data (never by importing the gate module) so both plugins see the same state
directory and receipt key.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ContractError

SHARED_CONFIG_NAME = "batch-integrate.yaml"
GATE_CONFIG_NAME = "worktree-gate.yaml"
STATE_DIR_NAME = "worktree-gate"
#: Settings this module reads from the host's plugin config (``ctx.get_config``).
HOST_CONFIG_KEYS: tuple[str, ...] = ()
BOARDS_SUBDIR = ("kanban", "boards")
DEFAULT_REQUIRED_SECTIONS = ("Summary", "Evidence", "Merge Danger")
DEFAULT_TITLE_MAX_LENGTH = 100
DEFAULT_PR_LABEL = "ai-bot"
DEFAULT_CMD_TIMEOUT_SECONDS = 900
DEFAULT_LOCK_TIMEOUT_SECONDS = 600
BOARD_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


def _default_hermes_home() -> Path:
    if sys.platform == "win32":
        base = (os.environ.get("LOCALAPPDATA") or "").strip()
        if base:
            return Path(base).expanduser() / "hermes"
        return Path.home() / "AppData" / "Local" / "hermes"
    return Path.home() / ".hermes"


def hermes_root(home: str | None = None) -> Path:
    """``HERMES_HOME`` with a trailing ``/profiles/<name>`` removed."""
    raw = home or os.environ.get("HERMES_HOME") or str(_default_hermes_home())
    path = Path(raw).expanduser()
    parts = path.parts
    if len(parts) >= 2 and parts[-2] == "profiles" and parts[-1] not in ("", ".", ".."):
        path = path.parent.parent
    return path


def shared_config_path(root: Path | None = None) -> Path:
    return (root or hermes_root()) / SHARED_CONFIG_NAME


def gate_config_path(root: Path | None = None) -> Path:
    return (root or hermes_root()) / GATE_CONFIG_NAME


def load_shared(path: Path | None = None) -> dict[str, Any]:
    """Read one host YAML mapping; absent is empty, malformed is CONFIG_INVALID."""
    candidate = path or shared_config_path()
    if not candidate.is_file():
        return {}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - yaml ships with Hermes
        raise ContractError("CONFIG_INVALID", f"{candidate}: PyYAML is required to read shared config") from exc
    try:
        raw = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ContractError("CONFIG_INVALID", f"{candidate}: {exc}") from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ContractError("CONFIG_INVALID", f"{candidate}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ContractError("CONFIG_INVALID", f"{candidate}: top level must be a mapping")
    return data


def board_manifest_path(board: str, root: Path | None = None) -> Path:
    return (root or hermes_root()).joinpath(*BOARDS_SUBDIR, board, "orchestration.json")


def resolve_board(arg_board: str | None, env: Mapping[str, str] | None = None) -> str:
    """``--board`` > ``HERMES_KANBAN_BOARD`` > fail closed."""
    source = os.environ if env is None else env
    board = (arg_board or source.get("HERMES_KANBAN_BOARD") or "").strip()
    if not board:
        raise ContractError("MANIFEST_MISSING", "no board: pass --board or set HERMES_KANBAN_BOARD")
    if not BOARD_SLUG.match(board):
        raise ContractError("MANIFEST_INVALID", f"board_slug {board!r}")
    return board


def resolve_state_dir(
    env: Mapping[str, str] | None = None,
    shared: Mapping[str, Any] | None = None,
    gate: Mapping[str, Any] | None = None,
    *,
    root: Path | None = None,
) -> Path:
    """``HERMES_GATE_STATE_DIR`` > gate yaml > batch yaml > ``<hermes_root>/worktree-gate``."""
    source = os.environ if env is None else env
    configured = (source.get("HERMES_GATE_STATE_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    for mapping in (gate or {}, shared or {}):
        value = mapping.get("state_dir")
        if value is None:
            continue
        if not isinstance(value, str):
            raise ContractError("CONFIG_INVALID", f"state_dir must be a string, got {type(value).__name__}")
        if value.strip():
            return Path(value.strip()).expanduser()
    return (root or hermes_root()) / STATE_DIR_NAME


@dataclass(frozen=True)
class Settings:
    """Resolved settings for one invocation."""

    state_dir: Path = field(default_factory=lambda: hermes_root() / STATE_DIR_NAME)
    tmp_worktree_root: str = ""
    require_pr_body_sections: tuple[str, ...] = DEFAULT_REQUIRED_SECTIONS
    title_max_length: int = DEFAULT_TITLE_MAX_LENGTH
    default_pr_label: str = DEFAULT_PR_LABEL
    default_pr_draft: bool = True
    evidence_key_file: str = ""
    extra_safe_env: tuple[str, ...] = ()
    cmd_timeout_seconds: int = DEFAULT_CMD_TIMEOUT_SECONDS
    allow_repo_overlay: bool = False
    lock_timeout_seconds: int = DEFAULT_LOCK_TIMEOUT_SECONDS


def _as_bool(value: Any, *, key: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    raise ContractError("CONFIG_INVALID", f"{key} must be a boolean, got {value!r}")


def _as_int(value: Any, *, key: str, default: int, minimum: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ContractError("CONFIG_INVALID", f"{key} must be an integer >= {minimum}, got {value!r}")
    return value


def _as_str(value: Any, *, key: str, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ContractError("CONFIG_INVALID", f"{key} must be a string, got {value!r}")
    return value


def _as_sections(value: Any, *, key: str) -> tuple[str, ...]:
    if value is None:
        return DEFAULT_REQUIRED_SECTIONS
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple)):
        if not all(isinstance(name, str) for name in value):
            raise ContractError("CONFIG_INVALID", f"{key} must be a list of strings")
        return tuple(name for name in value if name)
    raise ContractError("CONFIG_INVALID", f"{key} must be a string or a list of strings")


def _as_string_tuple(value: Any, *, key: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ContractError("CONFIG_INVALID", f"{key} must be a list of strings")
    if not all(isinstance(item, str) and item for item in value):
        raise ContractError("CONFIG_INVALID", f"{key} must be a list of non-empty strings")
    return tuple(value)


def load_settings(env: Mapping[str, str] | None = None, root: Path | None = None) -> Settings:
    """Gate settings shared as data, then batch-integrate settings over defaults."""
    source = os.environ if env is None else env
    base = root if root is not None else hermes_root(source.get("HERMES_HOME"))
    shared = load_shared(base / SHARED_CONFIG_NAME)
    gate = load_shared(base / GATE_CONFIG_NAME)

    raw_label = shared.get("default_pr_label", DEFAULT_PR_LABEL)
    if raw_label is None:
        label = ""
    elif isinstance(raw_label, str):
        label = raw_label
    else:
        raise ContractError("CONFIG_INVALID", f"default_pr_label must be a string, got {raw_label!r}")

    key_file = (
        source.get("HERMES_GATE_EVIDENCE_KEY_FILE")
        or source.get("HERMES_REVIEW_EVIDENCE_KEY_FILE")
        or _as_str(gate.get("evidence_key_file"), key="evidence_key_file", default="")
        or _as_str(shared.get("evidence_key_file"), key="evidence_key_file", default="")
    )
    return Settings(
        state_dir=resolve_state_dir(source, shared, gate, root=base),
        tmp_worktree_root=_as_str(shared.get("tmp_worktree_root"), key="tmp_worktree_root", default=""),
        require_pr_body_sections=_as_sections(shared.get("require_pr_body_sections"), key="require_pr_body_sections"),
        title_max_length=_as_int(
            shared.get("title_max_length"),
            key="title_max_length",
            default=DEFAULT_TITLE_MAX_LENGTH,
            minimum=1,
        ),
        default_pr_label=label,
        default_pr_draft=_as_bool(shared.get("default_pr_draft"), key="default_pr_draft", default=True),
        evidence_key_file=key_file,
        extra_safe_env=_as_string_tuple(gate.get("extra_safe_env"), key="extra_safe_env"),
        cmd_timeout_seconds=_as_int(
            gate.get("cmd_timeout_seconds"),
            key="cmd_timeout_seconds",
            default=DEFAULT_CMD_TIMEOUT_SECONDS,
            minimum=1,
        ),
        allow_repo_overlay=_as_bool(gate.get("allow_repo_overlay"), key="allow_repo_overlay", default=False),
        lock_timeout_seconds=_as_int(
            gate.get("lock_timeout_seconds"),
            key="lock_timeout_seconds",
            default=DEFAULT_LOCK_TIMEOUT_SECONDS,
        ),
    )
