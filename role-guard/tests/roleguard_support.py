"""Importable helpers for the role-guard suite.

The fixture *data* lives here rather than in ``conftest.py`` because every module
in this repo has a ``tests/conftest.py`` and a plain ``from conftest import ...``
resolves to whichever one pytest imported first when the whole repo is collected.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
for _path in (PLUGIN_DIR, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from policy import Config, Policy  # noqa: E402

# The pre-M1 keys; the only way to get the legacy default mapping.
LEGACY_KEYS: dict[str, Any] = {
    "worker_profiles": ["orchestrator", "scout", "builder", "reviewer"],
    "operator_profiles": ["default"],
}

REVIEWER_RUNNERS: dict[str, list[str]] = {
    "hermes-gate": ["verify", "collect", "review-run"],
    "worktree_gate": ["verify", "collect", "review-run"],
    "hermes": ["verify", "collect", "review-run"],
    "verify-preset": ["*"],
    "review-run": ["*"],
}

# Explicit v2 equivalent of the legacy default mapping, so the round trip
# (legacy keys vs roles block) can be asserted decision by decision.
ROLE_CONFIG: dict[str, Any] = {
    "roles": {
        "orchestrator": {
            "profiles": ["orchestrator"],
            "mode": "docs_only",
            "write_globs": [".planning/**"],
            "worktree_boundary": False,
        },
        "scout": {"profiles": ["scout"], "mode": "rw", "scratch_only": True, "worktree_boundary": False},
        "builder": {"profiles": ["builder"], "mode": "rw"},
        "reviewer": {"profiles": ["reviewer"], "mode": "readonly", "allowed_runners": REVIEWER_RUNNERS},
    },
    "operator_profiles": ["default"],
}


def _load_plugin() -> Any:
    """Load ``role-guard/__init__.py`` as a plain module, like the plugin host does."""
    spec = importlib.util.spec_from_file_location("role_guard_plugin", PLUGIN_DIR / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLUGIN = _load_plugin()


def _policy(host: Any, data: Any) -> Policy:
    root, ws, env = host
    # pytest's tmp_path lives under /tmp or /var/folders, which are real scratch
    # roots; pin the scratch list so control-pattern matching is what is tested.
    data = dict(data)
    data.setdefault("scratch_roots", [str(env["TMPDIR"]), str(ws)])
    return Policy(Config.from_mapping(data), root=root, env=env)


def make_policy(host: Any, **overrides: Any) -> Policy:
    """Legacy policy: ``worker_profiles`` compile into today's default mapping."""
    data = dict(LEGACY_KEYS)
    data.update(overrides)
    return _policy(host, data)


def make_role_policy(host: Any, **overrides: Any) -> Policy:
    """v2 policy: every role and profile comes from config."""
    data: dict[str, Any] = {
        "roles": {name: dict(spec) for name, spec in ROLE_CONFIG["roles"].items()},
        "operator_profiles": list(ROLE_CONFIG["operator_profiles"]),
    }
    data.update(overrides)
    return _policy(host, data)


class FakeCtx:
    """Minimal host context that follows the real ``PluginContext.get_config`` contract.

    The host returns the caller's ``default`` for a key that the plugin config does
    not set (``hermes_cli/plugins_context.py``), so a fixture without a key must
    behave like a host whose config omits it — not like a config holding ``None``.
    """

    def __init__(self, settings: Any = None):
        self.settings = dict(settings or {})
        self.hooks: dict[str, Any] = {}

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def register_hook(self, name: str, callback: Any) -> None:
        self.hooks[name] = callback
