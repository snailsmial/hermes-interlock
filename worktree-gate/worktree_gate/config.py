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

SHARED_CONFIG_NAME = "worktree-gate.yaml"
STATE_DIR_NAME = "worktree-gate"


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
        data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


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
        return Path(configured).expanduser()
    from_shared = str((shared or {}).get("state_dir") or "").strip()
    if from_shared:
        return Path(from_shared).expanduser()
    return (root or hermes_root()) / STATE_DIR_NAME


def load_settings(env: Mapping[str, str] | None = None, root: Path | None = None) -> Settings:
    source = os.environ if env is None else env
    shared = load_shared(shared_config_path(root))

    def pick(key: str, default: Any) -> Any:
        return shared.get(key, default)

    return Settings(
        state_dir=resolve_state_dir(source, shared, root),
        lock_timeout_seconds=int(pick("lock_timeout_seconds", 600)),
        cmd_timeout_seconds=int(pick("cmd_timeout_seconds", 900)),
        allow_repo_overlay=bool(pick("allow_repo_overlay", False)),
        evidence_key_file=str(
            source.get("HERMES_GATE_EVIDENCE_KEY_FILE")
            or source.get("HERMES_REVIEW_EVIDENCE_KEY_FILE")  # deprecated alias
            or pick("evidence_key_file", "")
            or ""
        ),
        tty_approval_timeout_seconds=int(pick("tty_approval_timeout_seconds", 120)),
        extra_safe_env=tuple(pick("extra_safe_env", ()) or ()),
        enforce=truthy(pick("enforce", False)),
    )


def truthy(value: Any) -> bool:
    """``true``/``1``/``yes``/``on`` in a shared YAML, not ``bool("false")``."""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)
