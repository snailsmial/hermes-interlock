"""Contract: the role-guard.yaml rendered by kanban-ops loads in role-guard."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "kanban-ops", ROOT / "role-guard", ROOT / "worktree-gate"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import host_setup  # noqa: E402
import policy  # noqa: E402
from worktree_gate import cli as gate_cli  # noqa: E402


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
    assert config.config_warnings == ()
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


REVIEWER_GATE_SUBCOMMANDS = ("verify", "collect", "review-run")


def _policy_for_config_text(tmp_path: Path, label: str, text: str):
    home = tmp_path / label / "hermes"
    home.mkdir(parents=True)
    workspace = tmp_path / label / "ws"
    workspace.mkdir(parents=True)
    config = policy.Config.from_mapping(yaml.safe_load(text))
    assert config.config_errors == (), [error.message for error in config.config_errors]
    env = {
        "HERMES_KANBAN_WORKSPACE": str(workspace),
        "TMPDIR": str(tmp_path / "tmp"),
        "HERMES_HOME": str(home),
    }
    return home, policy.Policy(config, root=home, env=env)


def test_example_and_generated_configs_allow_the_reviewer_gate_workflow(tmp_path: Path):
    mappings = {
        "builder": ("codex",),
        "orchestrator": ("planner",),
        "reviewer": ("checker",),
        "scout": ("scout-agent",),
    }
    configs = [
        ("generated", host_setup.render_config(mappings, ("default",)), "checker"),
        (
            "example",
            (ROOT / "role-guard" / "role-guard.example.yaml").read_text(encoding="utf-8"),
            "reviewer",
        ),
    ]
    for label, text, profile in configs:
        _, pol = _policy_for_config_text(tmp_path, label, text)
        for binary in ("hermes gate", "hermes-gate"):
            for subcommand in REVIEWER_GATE_SUBCOMMANDS:
                command = f"{binary} {subcommand} t1"
                decision = pol.evaluate("terminal", {"command": command}, profile)
                assert decision.allowed, (label, profile, command, decision)
            denied = pol.evaluate("terminal", {"command": f"{binary} keygen"}, profile)
            assert denied.code == "RUNNER_DENIED", (label, binary, denied)
            operator_only = pol.evaluate("terminal", {"command": f"{binary} approve-merge t1"}, profile)
            assert operator_only.code == "OPERATOR_ACTION", (label, binary, operator_only)


def test_allowlist_check_agrees_with_policy_for_both_binaries(tmp_path: Path, monkeypatch, capsys):
    mappings = {
        "builder": ("codex",),
        "orchestrator": ("planner",),
        "reviewer": ("checker",),
        "scout": ("scout-agent",),
    }
    generated = host_setup.render_config(mappings, ("default",))
    example = (ROOT / "role-guard" / "role-guard.example.yaml").read_text(encoding="utf-8")
    configs = [("generated", generated, "checker"), ("example", example, "reviewer")]
    for label, text, profile in configs:
        home, pol = _policy_for_config_text(tmp_path, label, text)
        (home / "role-guard.yaml").write_text(text, encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(home))
        for runner, binary in (("hermes-gate", "hermes-gate"), ("hermes", "hermes gate")):
            exit_code = gate_cli.main(["allowlist", "--check", "--profile", profile, "--runner", runner])
            captured = capsys.readouterr()
            assert exit_code == 0, (label, runner, captured.out, captured.err)
            assert "match" in captured.out
            for subcommand in REVIEWER_GATE_SUBCOMMANDS:
                decision = pol.evaluate("terminal", {"command": f"{binary} {subcommand} t1"}, profile)
                assert decision.allowed, (label, runner, subcommand, decision)


def test_shipped_reviewer_runner_configs_ship_the_gate_review_subcommands():
    example = yaml.safe_load((ROOT / "role-guard" / "role-guard.example.yaml").read_text(encoding="utf-8"))
    fragment_path = ROOT / "kanban-ops" / "templates" / "fragments" / "reviewer.yaml"
    fragment = yaml.safe_load(fragment_path.read_text(encoding="utf-8"))
    manifest = yaml.safe_load((ROOT / "role-guard" / "plugin.yaml").read_text(encoding="utf-8"))
    sources = {
        "example": example["roles"]["reviewer"]["allowed_runners"],
        "fragment": fragment["roles"]["reviewer"]["allowed_runners"],
        "manifest": manifest["config_schema"]["reviewer_allowed_runners"]["default"],
    }
    for label, runners in sources.items():
        for binary in ("hermes", "hermes-gate"):
            assert list(runners[binary]) == list(REVIEWER_GATE_SUBCOMMANDS), (label, binary, runners[binary])
