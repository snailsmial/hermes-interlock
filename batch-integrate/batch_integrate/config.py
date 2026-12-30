"""Host-wide settings and board paths for batch-integrate.

Nothing here is profile-scoped: the integration worktree and the receipt
evidence it cites are shared by every profile on the host, exactly like the
``worktree-gate`` state directory it reads.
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
STATE_DIR_NAME = "worktree-gate"
#: Settings this module reads from the host's plugin config (``ctx.get_config``).
HOST_CONFIG_KEYS: tuple[str, ...] = ()
BOARDS_SUBDIR = ("kanban", "boards")
DEFAULT_REQUIRED_SECTIONS = ("Summary", "Evidence", "Merge Danger")
DEFAULT_TITLE_MAX_LENGTH = 100
DEFAULT_PR_LABEL = "ai-bot"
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


def load_shared(path: Path | None = None) -> dict[str, Any]:
    """Read the optional host config; absent, unreadable or non-mapping is empty."""
    candidate = path or shared_config_path()
    if not candidate.is_file():
        return {}
    try:
        import yaml
    except ImportError:  # pragma: no cover - yaml ships with Hermes
        return {}
    try:
        data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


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


def resolve_state_dir(env: Mapping[str, str] | None = None, shared: Mapping[str, Any] | None = None) -> Path:
    """The same state directory ``worktree-gate`` writes receipts into."""
    source = os.environ if env is None else env
    configured = (source.get("HERMES_GATE_STATE_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    from_shared = str((shared or {}).get("state_dir") or "").strip()
    if from_shared:
        return Path(from_shared).expanduser()
    return hermes_root() / STATE_DIR_NAME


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


def _as_bool(value: Any, *, default: bool) -> bool:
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
    return bool(value)


def _as_int(value: Any, *, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_sections(value: Any) -> tuple[str, ...]:
    if value is None:
        return DEFAULT_REQUIRED_SECTIONS
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(name) for name in value if name is not None and str(name))
    return DEFAULT_REQUIRED_SECTIONS


def load_settings(env: Mapping[str, str] | None = None, root: Path | None = None) -> Settings:
    """Shared host config over these defaults; the shared file is optional."""
    source = os.environ if env is None else env
    shared = load_shared(shared_config_path(root) if root is not None else None)

    def pick(key: str, default: Any) -> Any:
        return shared.get(key, default)

    raw_label = pick("default_pr_label", DEFAULT_PR_LABEL)
    return Settings(
        state_dir=resolve_state_dir(source, shared),
        tmp_worktree_root=str(pick("tmp_worktree_root", "") or ""),
        require_pr_body_sections=_as_sections(pick("require_pr_body_sections", DEFAULT_REQUIRED_SECTIONS)),
        title_max_length=_as_int(pick("title_max_length", DEFAULT_TITLE_MAX_LENGTH), default=DEFAULT_TITLE_MAX_LENGTH),
        default_pr_label="" if raw_label is None else str(raw_label),
        default_pr_draft=_as_bool(pick("default_pr_draft", True), default=True),
        evidence_key_file=str(
            source.get("HERMES_GATE_EVIDENCE_KEY_FILE") or source.get("HERMES_REVIEW_EVIDENCE_KEY_FILE") or ""
        ),
    )
