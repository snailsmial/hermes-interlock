"""role-guard: two-tier ``pre_tool_call`` policy for multi-profile Hermes hosts.

Tier 1 protects the orchestration contract for every profile (including the
operator profile) and ignores the kill switch; tier 2 is the declarative,
config-driven role policy (``roles.<role>.profiles`` + ``mode``) and can be
disabled with ``ROLE_GUARD_DISABLE``. Profiles that are not mapped to a role are
denied, so the guard never silently allows a host's own agent names.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:  # package import when loaded by the plugin loader
    from .policy import Config, ConfigError, Decision, Policy, hermes_root
except ImportError:  # pragma: no cover - plain-module import (tests)
    from policy import Config, ConfigError, Decision, Policy, hermes_root

PLUGIN_ID = "role-guard"
_SETTING_KEYS = (
    "enabled",
    "shared_config_path",
    "roles",
    "unmapped_profile_policy",
    "strict_config",
    "worker_profiles",
    "operator_profiles",
    "orchestrator_write_globs",
    "scratch_roots",
    "always_control_patterns",
    "worker_control_patterns",
    "protected_control_code_patterns",
    "protected_read_patterns",
    "protected_db_patterns",
    "guarded_env_patterns",
    "operator_only_commands",
    "gated_title_prefixes",
    "enforce_worktree_boundary",
    "reviewer_allowed_runners",
    "role_overrides",
)

#: Sentinel default for ``get_config``: the host returns this exact object when the
#: plugin config does not set the key, so it never enters the settings mapping.
_UNSET = object()

_policy: Policy | None = None
_announced: set[str] = set()


def profile_name(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    for key in ("HERMES_PROFILE_NAME", "HERMES_PROFILE"):
        value = str(source.get(key) or "").strip()
        if value:
            return value
    home = str(source.get("HERMES_HOME") or "").strip()
    if home:
        parts = Path(home).expanduser().parts
        # upstream: the host accepts only a direct child of its profiles root.
        if len(parts) >= 2 and parts[-2] == "profiles" and parts[-1] not in ("", ".", ".."):
            return parts[-1]
    return "default"


def _shared_path(ctx: Any, settings: Mapping[str, Any]) -> Path | None:
    configured = str(settings.get("shared_config_path") or "").strip()
    candidate = Path(configured).expanduser() if configured else hermes_root() / "role-guard.yaml"
    return candidate if candidate.is_file() else None


def load_shared(path: Path | None) -> tuple[dict[str, Any], ConfigError | None]:
    """Read the host-shared YAML; a file that cannot be parsed is a tier-1 error.

    ``yaml.YAMLError`` is not a ``ValueError``, so an unparsable file used to raise
    straight out of ``register()`` and the host dropped the plugin without a hook —
    the guard disappeared instead of blocking. The failure is returned as a config
    error so ``evaluate`` denies every call.
    """
    if path is None:
        return {}, None
    try:
        import yaml  # optional at import time
    except ImportError:  # pragma: no cover - PyYAML is a declared dependency
        return {}, ConfigError(
            "CONFIG_INVALID", "PyYAML is not installed, so the shared role config cannot be read.", tier=1
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return {}, ConfigError("CONFIG_INVALID", f"{path} cannot be read: {exc}", tier=1)
    except yaml.YAMLError as exc:
        return {}, ConfigError("CONFIG_INVALID", f"{path} is not valid YAML: {exc}", tier=1)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return {}, ConfigError("CONFIG_INVALID", f"{path} must be a mapping of settings.", tier=1)
    return data, None


def _read_settings(ctx: Any) -> tuple[dict[str, Any], tuple[ConfigError, ...], tuple[str, ...]]:
    """Settings, load errors and the unknown keys the shared YAML carried."""
    settings: dict[str, Any] = {}
    errors: list[ConfigError] = []
    for key in _SETTING_KEYS:
        try:
            value = ctx.get_config(key, _UNSET)
        except Exception:  # pragma: no cover - rejected config path
            continue
        if value is not None and value is not _UNSET:
            settings[key] = value
    path = _shared_path(ctx, settings)
    shared, error = load_shared(path)
    if error is not None:
        errors.append(error)
    elif path is None and str(settings.get("shared_config_path") or "").strip():
        errors.append(
            ConfigError(
                "CONFIG_INVALID",
                f"shared_config_path {settings.get('shared_config_path')!r} does not exist; "
                "the shared role config is authoritative, so this is not ignored silently.",
                tier=1,
            )
        )
    for key in _SETTING_KEYS:
        if key in shared:
            settings[key] = shared[key]
    unknown = tuple(sorted(str(key) for key in shared if key not in _SETTING_KEYS))
    return settings, tuple(errors), unknown


def read_settings(ctx: Any) -> dict[str, Any]:
    """Read this plugin's settings; the shared YAML is authoritative for security keys.

    ``PluginContext.get_config`` returns the caller's ``default`` when the host
    config does not set a key, so only explicitly-set keys may enter the mapping:
    a sentinel default keeps ``Config()`` defaults from masquerading as host
    configuration (that is what makes a config-less host ``CONFIG_INVALID``).
    """
    settings, _errors, _unknown = _read_settings(ctx)
    return settings


def build_policy(ctx: Any = None, env: Mapping[str, str] | None = None) -> Policy:
    if ctx is None:
        return Policy(Config.from_mapping({}), root=hermes_root(), env=env)
    settings, errors, unknown = _read_settings(ctx)
    config = Config.from_mapping(settings, unknown_keys=unknown, load_errors=errors)
    return Policy(config, root=hermes_root(), env=env)


def _announce(policy: Policy) -> None:
    """Surface config warnings/errors once per process; the hook itself stays silent."""
    messages = list(policy.config.config_warnings) + [
        f"[{error.code}] {error.message}" for error in policy.config.config_errors
    ]
    for message in messages:
        if message in _announced:
            continue
        _announced.add(message)
        print(f"role-guard: warning: {message}", file=sys.stderr)


def _on_pre_tool_call(tool_name: str = "", args: Any = None, **_: Any) -> dict[str, str] | None:
    if _policy is None:  # pragma: no cover - register() always runs first
        return None
    profile = profile_name()
    try:
        decision: Decision = _policy.evaluate(
            tool_name, args if isinstance(args, dict) else {}, profile, env=os.environ
        )
    except Exception as exc:  # fail closed: a broken policy must never open the gate
        return {
            "action": "block",
            "message": f"role-guard ({profile}): [POLICY_ERROR] {type(exc).__name__}: {exc}",
        }
    if decision.allowed:
        return None
    return {"action": "block", "message": f"role-guard ({profile}): [{decision.code}] {decision.reason}"}


def register(ctx: Any) -> None:
    global _policy
    try:
        _policy = build_policy(ctx)
    except Exception as exc:  # a load failure must not remove the hook (fail open)
        fallback = Policy(Config(), root=hermes_root())
        fallback.config.config_errors = (
            *fallback.config.config_errors,
            ConfigError(
                "CONFIG_INVALID",
                f"role-guard could not load its settings ({type(exc).__name__}: {exc}); the guard blocks until "
                "the configuration is fixed.",
                tier=1,
            ),
        )
        _policy = fallback
    _announce(_policy)
    hook = getattr(ctx, "register_hook", None)
    if hook is None:  # pragma: no cover - host without hooks
        return
    hook("pre_tool_call", _on_pre_tool_call)
