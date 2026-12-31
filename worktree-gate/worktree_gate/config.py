"""Host-shared configuration.

``ctx.state.data_dir`` is profile-scoped, so a build lock or a receipt store
under it would never be shared between the builder and reviewer profiles.
Everything here resolves to one host-wide directory instead.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ContractError

SHARED_CONFIG_NAME = "worktree-gate.yaml"
STATE_DIR_NAME = "worktree-gate"
_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"0", "false", "no", "off"})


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
    candidate = path or shared_config_path()
    if not candidate.is_file():
        return {}
    try:
        import yaml
    except ImportError:  # pragma: no cover - yaml ships with Hermes
        return {}
    try:
        text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ContractError("CONFIG_INVALID", f"{candidate}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as exc:
        raise ContractError("CONFIG_INVALID", f"{candidate}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ContractError("CONFIG_INVALID", f"{candidate}: expected a YAML mapping")
    return data


def _config_bool(value: Any, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _BOOL_TRUE:
            return True
        if lowered in _BOOL_FALSE:
            return False
    raise ContractError("CONFIG_INVALID", f"{key} must be a boolean, got {value!r}")


def _config_int(value: Any, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError("CONFIG_INVALID", f"{key} must be an integer, got {value!r}")
    if value < 0:
        raise ContractError("CONFIG_INVALID", f"{key} must be non-negative, got {value!r}")
    return value


def _config_str(value: Any, key: str) -> str:
    if not isinstance(value, str):
        raise ContractError("CONFIG_INVALID", f"{key} must be a string, got {value!r}")
    return value


def _config_str_list(value: Any, key: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item for item in value):
        raise ContractError("CONFIG_INVALID", f"{key} must be a list of environment variable names")
    return tuple(value)


@dataclass(frozen=True)
class Settings:
    """Resolved host settings for one invocation."""

    state_dir: Path
    lock_timeout_seconds: int = 600
    cmd_timeout_seconds: int = 900
    allow_repo_overlay: bool = False
    evidence_key_file: str = ""
    tty_approval_timeout_seconds: int = 120
    extra_safe_env: tuple[str, ...] = ()
    enforce: bool = False

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "verify.lock"

    @property
    def receipts_dir(self) -> Path:
        return self.state_dir / "receipts"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"


def _expand_path(raw: str, key: str) -> Path:
    try:
        return Path(raw).expanduser()
    except (OSError, RuntimeError) as exc:
        raise ContractError("CONFIG_INVALID", f"{key} {raw!r} cannot be expanded: {exc}") from exc


def expand_path(raw: str, key: str = "path") -> Path:
    """Public wrapper so commands and hooks expand configured paths fail-closed."""
    return _expand_path(raw, key)


def resolve_state_dir(
    env: Mapping[str, str] | None = None, shared: Mapping[str, Any] | None = None, root: Path | None = None
) -> Path:
    """``HERMES_GATE_STATE_DIR`` > shared ``state_dir`` > ``<hermes_root>/worktree-gate``.

    Deliberately *not* under ``cache/``: that directory is a worker scratch root,
    and the receipt store must not be writable by the profiles it judges.
    """
    source = os.environ if env is None else env
    configured = (source.get("HERMES_GATE_STATE_DIR") or "").strip()
    if configured:
        return _expand_path(configured, "HERMES_GATE_STATE_DIR")
    values = shared or {}
    if values.get("state_dir") is not None:
        from_shared = _config_str(values["state_dir"], "state_dir").strip()
        if from_shared:
            return _expand_path(from_shared, "state_dir")
    return (root or hermes_root()) / STATE_DIR_NAME


def load_settings(env: Mapping[str, str] | None = None, root: Path | None = None) -> Settings:
    source = os.environ if env is None else env
    path = shared_config_path(root)
    shared = load_shared(path)
    try:
        return _build_settings(source, shared, root)
    except ContractError as exc:
        if exc.code == "CONFIG_INVALID" and str(path) not in exc.detail:
            raise ContractError("CONFIG_INVALID", f"{path}: {exc.detail}") from exc
        raise


def _build_settings(source: Mapping[str, str], shared: Mapping[str, Any], root: Path | None) -> Settings:
    def pick(key: str, default: Any) -> Any:
        value = shared.get(key)
        return default if value is None else value

    shared_key_file = _config_str(pick("evidence_key_file", ""), "evidence_key_file")
    key_file = str(
        source.get("HERMES_GATE_EVIDENCE_KEY_FILE")
        or source.get("HERMES_REVIEW_EVIDENCE_KEY_FILE")  # deprecated alias
        or shared_key_file
        or ""
    )
    if key_file.strip():
        _expand_path(key_file.strip(), "evidence_key_file")
    return Settings(
        state_dir=resolve_state_dir(source, shared, root),
        lock_timeout_seconds=_config_int(pick("lock_timeout_seconds", 600), "lock_timeout_seconds"),
        cmd_timeout_seconds=_config_int(pick("cmd_timeout_seconds", 900), "cmd_timeout_seconds"),
        allow_repo_overlay=_config_bool(pick("allow_repo_overlay", False), "allow_repo_overlay"),
        evidence_key_file=key_file,
        tty_approval_timeout_seconds=_config_int(
            pick("tty_approval_timeout_seconds", 120), "tty_approval_timeout_seconds"
        ),
        extra_safe_env=_config_str_list(pick("extra_safe_env", ()), "extra_safe_env"),
        enforce=_config_bool(pick("enforce", False), "enforce"),
    )


def truthy(value: Any) -> bool:
    """``true``/``1``/``yes``/``on`` in a shared YAML, not ``bool("false")``."""
    if isinstance(value, str):
        return value.strip().lower() in _BOOL_TRUE
    return bool(value)
