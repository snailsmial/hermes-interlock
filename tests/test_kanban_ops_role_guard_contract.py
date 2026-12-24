"""Contract: the role-guard.yaml rendered by kanban-ops loads in role-guard."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "kanban-ops", ROOT / "role-guard"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import host_setup  # noqa: E402
import policy  # noqa: E402


def _load_role_guard_plugin():
    spec = importlib.util.spec_from_file_location("role_guard_plugin_contract", ROOT / "role-guard" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_authored_config(tmp_path: Path, mappings, operators):
    panel = _load_role_guard_plugin()
    text = host_setup.render_config(mappings, operators)
    path = tmp_path / "hermes" / "role-guard.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    shared, error = panel.load_shared(path)
    assert error is None, error
    config = policy.Config.from_mapping(shared)
    assert config.config_errors == (), [e.message for e in config.config_errors]
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env = {"HERMES_KANBAN_WORKSPACE": str(workspace), "TMPDIR": str(tmp_path / "tmp"), "HERMES_HOME": str(path.parent)}
    pol = policy.Policy(config, root=path.parent, env=env)
    return yaml.safe_load(text), config, pol, workspace


def test_generated_config_loads_without_config_errors_and_resolves_mapped_profiles(tmp_path):
    mappings = {
        "builder": ("codex", "claude-code"),
        "orchestrator": ("planner",),
        "reviewer": ("checker",),
        "scout": ("scout-agent",),
    }
    data, config, pol, workspace = _load_authored_config(tmp_path, mappings, ("default",))
    expected = {
        "codex": "builder",
        "claude-code": "builder",
        "planner": "orchestrator",
        "checker": "reviewer",
        "scout-agent": "scout",
    }
    assert data["unmapped_profile_policy"] == "deny"
    assert config.profile_roles == expected
    for profile, role_name in expected.items():
        role = pol.role_of(profile)
        assert role is not None, profile
        assert role.name == role_name
        decision = pol.evaluate("read_file", {"path": str(workspace / "notes.md")}, profile)
        assert decision.code != "UNMAPPED_PROFILE", (profile, decision)
    assert data["operator_profiles"] == ["default"]
    assert pol.is_operator("default")
    assert pol.role_of("default") is None
    assert pol.evaluate("read_file", {"path": str(workspace / "notes.md")}, "default").allowed
    stranger = pol.evaluate("read_file", {"path": str(workspace / "notes.md")}, "stranger")
    assert stranger.code == "UNMAPPED_PROFILE"


def test_generated_config_omits_roles_without_mapped_profiles_and_stays_loadable(tmp_path):
    data, config, pol, workspace = _load_authored_config(tmp_path, {"builder": ("shop",)}, ())
    assert set(data["roles"]) == {"builder"}
    assert config.profile_roles == {"shop": "builder"}
    assert pol.role_of("shop").name == "builder"
    assert pol.evaluate("read_file", {"path": str(workspace / "notes.md")}, "shop").allowed
    assert pol.evaluate("read_file", {"path": str(workspace / "notes.md")}, "unmapped").code == "UNMAPPED_PROFILE"
    # The root session resolves to "default"; without --operator default it stays unmapped.
    assert pol.is_operator("default") is False
    assert pol.evaluate("read_file", {"path": str(workspace / "notes.md")}, "default").code == "UNMAPPED_PROFILE"
