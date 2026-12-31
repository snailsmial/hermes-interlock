"""Host path resolution: the one place that knows where the board and state live."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

BOARD_DB_ENV = "HERMES_KANBAN_DB"
BOARD_ENV = "HERMES_KANBAN_BOARD"
KANBAN_HOME_ENV = "HERMES_KANBAN_HOME"
BOARD_DB_NAME = "kanban.db"
BOARDS_SUBDIR = ("kanban", "boards")
STATE_DIR_NAME = "kanban-ops"
DEFAULT_BOARD = "default"
#: Same grammar as the host's ``_BOARD_SLUG_RE`` (case is normalized to lower).
BOARD_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


def _default_hermes_home(source: Mapping[str, str]) -> Path:
    if sys.platform == "win32":
        base = (source.get("LOCALAPPDATA") or "").strip()
        if base:
            return Path(base).expanduser() / "hermes"
        return Path.home() / "AppData" / "Local" / "hermes"
    return Path.home() / ".hermes"


def hermes_root(env: Mapping[str, str] | None = None) -> Path:
    """``HERMES_HOME`` with a trailing ``/profiles/<name>`` removed."""
    source = os.environ if env is None else env
    raw = source.get("HERMES_HOME") or str(_default_hermes_home(source))
    path = Path(raw).expanduser()
    parts = path.parts
    if len(parts) >= 2 and parts[-2] == "profiles":
        # platform: only strip a trailing /profiles/<name>, not an ancestor named profiles
        path = path.parent.parent
    return path


def kanban_home(env: Mapping[str, str] | None = None) -> Path:
    """``HERMES_KANBAN_HOME`` else the host's shared root (never per-profile)."""
    source = os.environ if env is None else env
    override = (source.get(KANBAN_HOME_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    return hermes_root(source)


def _normalize_board_slug(value: object) -> str | None:
    slug = str(value).strip().lower() if value is not None else ""
    if not slug:
        return None
    if not BOARD_SLUG.match(slug):
        raise ValueError(
            f"board slug {value!r} is not a valid board name: must be 1-64 chars, "
            "alphanumerics / hyphens / underscores, not starting with '-' or '_'"
        )
    return slug


def _board_dir(source: Mapping[str, str], slug: str) -> Path:
    return kanban_home(source).joinpath(*BOARDS_SUBDIR, slug)


def _board_exists(source: Mapping[str, str], slug: str) -> bool:
    if slug == DEFAULT_BOARD:
        return True
    directory = _board_dir(source, slug)
    if not (directory / "board.json").exists():
        return False
    try:
        raw = json.loads((directory / "board.json").read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return True
    return not (isinstance(raw, dict) and raw.get("archived"))


def _current_board(source: Mapping[str, str]) -> str:
    path = kanban_home(source) / "kanban" / "current"
    try:
        candidate = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return DEFAULT_BOARD
    if not candidate:
        return DEFAULT_BOARD
    try:
        slug = _normalize_board_slug(candidate)
    except ValueError:
        return DEFAULT_BOARD
    if slug and _board_exists(source, slug):
        return slug
    return DEFAULT_BOARD


def board_db_path(explicit: str | None = None, env: Mapping[str, str] | None = None) -> Path:
    """``--db`` > ``HERMES_KANBAN_DB`` > ``HERMES_KANBAN_BOARD`` > ``kanban/current`` > root DB."""
    source = os.environ if env is None else env
    chosen = str(explicit or "").strip() or (source.get(BOARD_DB_ENV) or "").strip()
    if chosen:
        return Path(chosen).expanduser()
    raw_board = (source.get(BOARD_ENV) or "").strip()
    if raw_board:
        board = _normalize_board_slug(raw_board)
        assert board is not None
    else:
        board = _current_board(source)
    if board == DEFAULT_BOARD:
        return kanban_home(source) / BOARD_DB_NAME
    return _board_dir(source, board) / BOARD_DB_NAME


def named_board_missing(explicit: str | None = None, env: Mapping[str, str] | None = None) -> bool:
    """True when a non-default board was named by env and its DB is absent."""
    source = os.environ if env is None else env
    if str(explicit or "").strip() or (source.get(BOARD_DB_ENV) or "").strip():
        return False
    raw_board = (source.get(BOARD_ENV) or "").strip()
    if not raw_board:
        return False
    try:
        board = _normalize_board_slug(raw_board)
        if board is None or board == DEFAULT_BOARD:
            return False
        return not (board_db_path(explicit, source)).is_file()
    except ValueError:
        return True


def agents_dir(env: Mapping[str, str] | None = None) -> Path:
    return hermes_root(env) / ".agents"


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    return hermes_root(env) / STATE_DIR_NAME


def observer_state_path(explicit: str | None = None, env: Mapping[str, str] | None = None) -> Path:
    chosen = (explicit or "").strip()
    return Path(chosen).expanduser() if chosen else state_dir(env) / "observed.json"
