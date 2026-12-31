"""Shared contract: ``hermes flow init --check`` and role-guard agree on one YAML (#50)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "kanban-ops", ROOT / "role-guard"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import host_setup  # noqa: E402
import policy  # noqa: E402

BASE = "roles:\n  builder:\n    profiles:\n      - shop\n    mode: rw\noperator_profiles: []\n"

CASES = [
    ("valid_baseline", BASE, True),
    ("missing_mode", "roles:\n  builder:\n    profiles: [shop]\noperator_profiles: []\n", False),
    ("readwrite_mode", "roles:\n  builder:\n    profiles: [shop]\n    mode: readwrite\noperator_profiles: []\n", False),
    (
        "unknown_role_key",
        "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\n    colour: blue\noperator_profiles: []\n",
        False,
    ),
    (
        "unclosed_flow_sequence",
        "roles:\n  builder:\n    profiles: [shop\n    mode: rw\noperator_profiles: []\n",
        False,
    ),
    (
        "tab_indentation",
        "roles:\n\tbuilder:\n\t\tprofiles: [shop]\n\t\tmode: rw\noperator_profiles: []\n",
        False,
    ),
    (
        "unknown_unmapped_policy",
        BASE + "unmapped_profile_policy: ask\n",
        False,
    ),
    (
        "override_for_unmapped_profile",
        BASE + "role_overrides:\n  ghost:\n    mode: readonly\n",
        False,
    ),
    (
        "duplicate_roles_key",
        "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\n"
        "roles:\n  reviewer:\n    profiles: [check]\n    mode: readonly\n"
        "operator_profiles: []\n",
        False,
    ),
    (
        "trailing_comment",
        "roles:\n  builder:\n    profiles:\n      - shop\n    mode: rw  # builder may edit\noperator_profiles: []\n",
        True,
    ),
    (
        "four_space_indentation",
        "roles:\n    builder:\n        profiles:\n            - shop\n        mode: rw\noperator_profiles: []\n",
        True,
    ),
    (
        "unindented_list_items",
        "roles:\n  builder:\n    profiles:\n    - shop\n    mode: rw\noperator_profiles: []\n",
        True,
    ),
    (
        "quoted_roles",
        'roles:\n  "builder":\n    profiles: ["shop"]\n    mode: "rw"\noperator_profiles: []\n',
        True,
    ),
    (
        "flow_style_roles",
        "roles: {builder: {profiles: [shop], mode: rw}}\noperator_profiles: []\n",
        True,
    ),
    ("utf8_bom", "\ufeff" + BASE, True),
    (
        "custom_role_name",
        "roles:\n  tinkerer:\n    profiles: [shop]\n    mode: rw\noperator_profiles: []\n",
        True,
    ),
    (
        "impossible_yaml_date",
        BASE + "x: 2026-13-45\n",
        False,
    ),
    *[
        (f"invalid_regex_{key}", BASE + f'{key}: ["["]\n', False)
        for key in (
            "always_control_patterns",
            "worker_control_patterns",
            "protected_control_code_patterns",
            "protected_read_patterns",
            "protected_db_patterns",
            "guarded_env_patterns",
        )
    ],
    (
        "allowed_tools",
        "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\n"
        "    allowed_tools: [read_file, write_file]\noperator_profiles: []\n",
        True,
    ),
    (
        "valid_hermes_root_pattern",
        BASE + 'protected_read_patterns: ["{hermes_root}/secret.txt"]\n',
        True,
    ),
]


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "hermes" / "role-guard.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _host_check_ready(tmp_path: Path, text: str) -> bool:
    path = _write_config(tmp_path, text)
    host = host_setup.Host(
        platform="linux",
        hermes_version="1.0.0",
        requires_hermes=">=0.23.6",
        git="/usr/bin/git",
        gh=None,
        profiles=("shop",),
        config_path=path,
        config_exists=True,
    )
    checks = host_setup.check_items(host)
    return all(check.ready or not check.blocking for check in checks)


def _role_guard_accepts(tmp_path: Path, text: str) -> bool:
    path = _write_config(tmp_path, text)
    spec = importlib.util.spec_from_file_location(
        "role_guard_plugin_contract_check", ROOT / "role-guard" / "__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        shared, error = module.load_shared(path)
    except Exception:
        return False
    if error is not None:
        return False
    config = policy.Config.from_mapping(shared)
    if config.config_errors:
        return False
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    env = {
        "HERMES_KANBAN_WORKSPACE": str(workspace),
        "TMPDIR": str(tmp_path / "tmp"),
        "HERMES_HOME": str(path.parent),
    }
    guard = policy.Policy(config, root=path.parent, env=env)
    return guard.evaluate("read_file", {"path": str(workspace / "notes.md")}, "shop").allowed


@pytest.mark.parametrize(("name", "text", "expected"), CASES, ids=[case[0] for case in CASES])
def test_check_and_guard_reach_the_same_verdict(name: str, text: str, expected: bool, tmp_path: Path) -> None:
    host_ready = _host_check_ready(tmp_path, text)
    guard_ready = _role_guard_accepts(tmp_path, text)
    assert host_ready is expected, name
    assert guard_ready is expected, name
    assert host_ready is guard_ready, name


def test_without_operator_profiles_default_is_unmapped_not_operator(tmp_path: Path) -> None:
    text = "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\n"
    assert _host_check_ready(tmp_path, text) is True
    assert _role_guard_accepts(tmp_path, text) is True

    path = _write_config(tmp_path, text)
    host = host_setup.Host(
        platform="linux",
        hermes_version="1.0.0",
        requires_hermes=">=0.23.6",
        git="/usr/bin/git",
        gh=None,
        profiles=("default", "shop"),
        config_path=path,
        config_exists=True,
    )
    checks = host_setup.check_items(host)
    profiles_check = next(check for check in checks if check.name == "profiles")
    assert profiles_check.ready is False
    assert "default" in profiles_check.reason

    spec = importlib.util.spec_from_file_location(
        "role_guard_plugin_contract_check", ROOT / "role-guard" / "__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    shared, error = module.load_shared(path)
    assert error is None, error
    config = policy.Config.from_mapping(shared)
    assert config.config_errors == (), [e.message for e in config.config_errors]
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    env = {
        "HERMES_KANBAN_WORKSPACE": str(workspace),
        "TMPDIR": str(tmp_path / "tmp"),
        "HERMES_HOME": str(path.parent),
    }
    guard = policy.Policy(config, root=path.parent, env=env)
    decision = guard.evaluate("read_file", {"path": str(workspace / "notes.md")}, "default")
    assert decision.allowed is False
    assert decision.code == "UNMAPPED_PROFILE"
