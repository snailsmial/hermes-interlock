"""Guided host setup for `hermes flow init` (preflight, mapping, config render)."""

from __future__ import annotations

import json
from pathlib import Path

import host_setup
import pytest
import yaml


def _host(**overrides):
    values = {
        "platform": "darwin",
        "hermes_version": "1.0.8",
        "requires_hermes": ">=0.23.6",
        "git": "/usr/bin/git",
        "gh": None,
        "profiles": ("alpha", "beta"),
        "config_path": Path("/tmp/hermes/role-guard.yaml"),
        "config_exists": False,
    }
    values.update(overrides)
    return host_setup.Host(**values)


def test_supported_platforms_pass_and_others_are_refused():
    darwin = {c.name: c for c in host_setup.preflight_checks(_host(platform="darwin"))}
    linux = {c.name: c for c in host_setup.preflight_checks(_host(platform="linux"))}
    windows = {c.name: c for c in host_setup.preflight_checks(_host(platform="win32"))}
    other = {c.name: c for c in host_setup.preflight_checks(_host(platform="freebsd14"))}
    assert darwin["platform"].ready and linux["platform"].ready and windows["platform"].ready
    assert not other["platform"].ready
    assert "freebsd14" in other["platform"].reason


def test_hermes_version_must_satisfy_requires_hermes():
    ok = {c.name: c for c in host_setup.preflight_checks(_host(hermes_version="1.0.8"))}["hermes"]
    below = {c.name: c for c in host_setup.preflight_checks(_host(hermes_version="0.23.5"))}["hermes"]
    missing = {c.name: c for c in host_setup.preflight_checks(_host(hermes_version=None))}["hermes"]
    assert ok.ready
    assert not below.ready and "0.23.5" in below.reason and ">=0.23.6" in below.reason
    assert not missing.ready and "hermes" in missing.reason.lower()


def test_preflight_reports_git_and_optional_gh():
    host = _host(git=None, gh=None)
    checks = {c.name: c for c in host_setup.preflight_checks(host)}
    assert not checks["git"].ready
    assert checks["gh"].ready and checks["gh"].blocking is False
    assert "optional" in checks["gh"].reason
    present = {c.name: c for c in host_setup.preflight_checks(_host(gh="/opt/gh"))}["gh"]
    assert present.ready and "optional" in present.reason


def test_required_hermes_is_read_from_the_plugin_manifest():
    manifest = yaml.safe_load((host_setup.PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert host_setup.required_hermes() == manifest["requires_hermes"]


def test_version_parsing_handles_build_suffixes():
    assert host_setup.parse_version("Hermes Agent v1.0.8+965.g722ffa4 (2026.9.24)") == (1, 0, 8)
    assert host_setup.parse_version("0.23.6") == (0, 23, 6)
    assert host_setup.parse_version(None) is None
    assert host_setup.version_satisfies("1.0.8", ">=0.23.6")
    assert not host_setup.version_satisfies("0.23.5", ">=0.23.6")


def test_detect_host_treats_dangling_config_symlink_as_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(host_setup, "_probe_hermes_version", lambda: "1.0.8")
    hermes_root = tmp_path / ".hermes"
    hermes_root.mkdir()
    (hermes_root / "role-guard.yaml").symlink_to(hermes_root / "missing.yaml")
    host = host_setup.detect_host(hermes_root)
    assert host.config_exists is True


def test_list_profiles_reads_sorted_identity_directories_and_always_includes_default(tmp_path):
    root = tmp_path / "hermes"
    profiles = root / "profiles"
    (profiles / "beta").mkdir(parents=True)
    (profiles / "beta" / "config.yaml").write_text("{}\n", encoding="utf-8")
    (profiles / "alpha").mkdir()
    (profiles / "alpha" / "SOUL.md").write_text("contract\n", encoding="utf-8")
    (profiles / ".hidden").mkdir()
    (profiles / "not-a-dir").write_text("x", encoding="utf-8")
    assert host_setup.list_profiles(root) == ("alpha", "beta", "default")
    assert host_setup.list_profiles(tmp_path / "absent") == ("default",)


def test_list_profiles_ignores_ghost_tombstoned_and_invalidly_named_directories(tmp_path):
    root = tmp_path / "hermes"
    profiles = root / "profiles"
    (profiles / "live").mkdir(parents=True)
    (profiles / "live" / "profile.yaml").write_text("name: live\n", encoding="utf-8")
    (profiles / "dangling").mkdir()
    (profiles / "dangling" / ".env").symlink_to(profiles / "missing.env")
    (profiles / "empty").mkdir()
    (profiles / "away").mkdir()
    (profiles / "away" / "state.db").write_text("x", encoding="utf-8")
    (profiles / ".deleted").mkdir()
    (profiles / ".deleted" / "away").write_text("deleted\n", encoding="utf-8")
    (profiles / "Bad.Name").mkdir()
    (profiles / "Bad.Name" / "config.yaml").write_text("{}\n", encoding="utf-8")
    assert host_setup.list_profiles(root) == ("dangling", "default", "live")


def test_profile_soul_path_matches_host_profile_home_layout(tmp_path):
    root = tmp_path / "hermes"
    assert host_setup.profile_soul_path(root, "default") == root / "SOUL.md"
    assert host_setup.profile_soul_path(root, "shop") == root / "profiles" / "shop" / "SOUL.md"


def test_unmapped_profiles_names_default_when_not_operator_or_mapped():
    profiles = host_setup.list_profiles(Path("/nonexistent")) + ("shop", "ops")
    mappings = {"builder": ("shop",)}
    assert "default" in host_setup.unmapped_profiles(profiles, mappings, ("ops",))
    assert host_setup.unmapped_profiles(profiles, mappings, ("ops", "default")) == ()


def test_parse_mappings_accepts_repeatable_map_and_operator_flags():
    mappings, operators = host_setup.parse_mappings(
        ["builder=shop", "builder=shop-two", "reviewer=check"],
        ["ops", "root"],
    )
    assert mappings == {"builder": ("shop", "shop-two"), "reviewer": ("check",)}
    assert operators == ("ops", "root")


def test_parse_mappings_rejects_unknown_role_and_malformed_flag():
    with pytest.raises(host_setup.SetupError) as excinfo:
        host_setup.parse_mappings(["janitor=shop"], [])
    assert "janitor" in str(excinfo.value)
    with pytest.raises(host_setup.SetupError):
        host_setup.parse_mappings(["builder"], [])
    with pytest.raises(host_setup.SetupError):
        host_setup.parse_mappings(["builder="], [])


def test_parse_mappings_rejects_one_profile_in_two_roles_or_operator():
    with pytest.raises(host_setup.SetupError) as excinfo:
        host_setup.parse_mappings(["builder=shop", "reviewer=shop"], [])
    assert "shop" in str(excinfo.value)
    with pytest.raises(host_setup.SetupError):
        host_setup.parse_mappings(["builder=shop"], ["shop"])


def test_parse_mappings_rejects_invalid_profile_names():
    for bad in ("../evil", "has space", 'quote"x', "a/b"):
        with pytest.raises(host_setup.SetupError):
            host_setup.parse_mappings([f"builder={bad}"], [])


def test_unmapped_profiles_lists_every_unassigned_host_profile():
    assert host_setup.unmapped_profiles(
        ("alpha", "beta", "gamma"),
        {"builder": ("alpha",)},
        ("beta",),
    ) == ("gamma",)
    assert host_setup.unmapped_profiles(("alpha",), {"builder": ("alpha",)}, ()) == ()


def test_render_config_maps_profiles_and_omits_unmapped_roles():
    text = host_setup.render_config({"builder": ("shop",), "reviewer": ("check", "check-two")}, ("ops",))
    data = yaml.safe_load(text)
    assert set(data) == {"roles", "operator_profiles", "unmapped_profile_policy"}
    assert set(data["roles"]) == {"builder", "reviewer"}
    assert data["roles"]["builder"]["profiles"] == ["shop"]
    assert data["roles"]["builder"]["mode"] == "rw"
    assert data["roles"]["reviewer"]["profiles"] == ["check", "check-two"]
    assert data["operator_profiles"] == ["ops"]
    assert data["unmapped_profile_policy"] == "deny"


def test_render_config_role_specs_match_the_scaffold_fragments():
    import scaffold

    mappings = {role: (f"profile-{role}",) for role in scaffold.DEFAULT_ROLES}
    text = host_setup.render_config(mappings, ())
    data = yaml.safe_load(text)
    for role in scaffold.DEFAULT_ROLES:
        fragment = yaml.safe_load(scaffold.render_fragment(role))["roles"][role]
        expected = {key: value for key, value in fragment.items() if key != "profiles"}
        generated = {key: value for key, value in data["roles"][role].items() if key != "profiles"}
        assert generated == expected, role


def test_render_config_is_deterministic_and_quotes_profile_names():
    first = host_setup.render_config({"builder": ("zeta", "alpha")}, ("ops",))
    second = host_setup.render_config({"builder": ("alpha", "zeta")}, ("ops",))
    assert first == second
    assert 'profiles: ["alpha", "zeta"]' in first
    assert 'operator_profiles: ["ops"]' in first


def test_render_config_requires_at_least_one_role_mapping():
    with pytest.raises(host_setup.SetupError):
        host_setup.render_config({}, ("ops",))


def test_read_config_mappings_round_trips_the_generated_file():
    text = host_setup.render_config({"builder": ("shop",), "scout": ("look",)}, ("ops",))
    mappings, operators = host_setup.read_config_mappings(text)
    assert mappings == {"builder": ("shop",), "scout": ("look",)}
    assert operators == ("ops",)
    with pytest.raises(host_setup.SetupError):
        host_setup.read_config_mappings("roles: {}\n")


def test_read_config_mappings_accepts_block_style_yaml_lists():
    text = (
        "roles:\n"
        "  builder:\n"
        "    profiles:\n"
        "      - shop\n"
        "      - shop-two\n"
        "    mode: rw\n"
        "operator_profiles:\n"
        "  - default\n"
    )
    mappings, operators = host_setup.read_config_mappings(text)
    assert mappings == {"builder": ("shop", "shop-two")}
    assert operators == ("default",)


def _snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def _fake_host(monkeypatch, root: Path, **overrides):
    import kanban_ops_plugin as plugin

    setup = getattr(plugin, "host_setup", host_setup)
    platform = overrides.get("platform", "darwin")
    version = overrides.get("hermes_version", "1.0.8")
    git = overrides.get("git", "/usr/bin/git")
    gh = overrides.get("gh", None)

    def detect(hermes_root: Path) -> host_setup.Host:
        config_path = hermes_root / setup.CONFIG_FILENAME
        return host_setup.Host(
            platform=platform,
            hermes_version=version,
            requires_hermes=">=0.23.6",
            git=git,
            gh=gh,
            profiles=setup.list_profiles(hermes_root),
            config_path=config_path,
            config_exists=setup._path_present(config_path),
        )

    monkeypatch.setattr(setup, "detect_host", detect)
    for name in overrides.get("profiles", ("shop", "ops")):
        profile = root / "profiles" / name
        profile.mkdir(parents=True, exist_ok=True)
        marker = profile / "config.yaml"
        if not marker.exists():
            marker.write_text("{}\n", encoding="utf-8")


def _init_args(root: Path, project: Path, *extra: str) -> list[str]:
    return ["init", "--hermes-root", str(root), "--project", str(project), "--roles", "builder", *extra]


def _mapped_args() -> list[str]:
    return ["--map", "builder=shop", "--operator", "ops", "--operator", "default"]


def test_cli_preview_writes_nothing_and_shows_files_contents_and_commands(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    before = _snapshot(root)
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--base-branch", "main"))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert _snapshot(root) == before
    assert not (root / host_setup.CONFIG_FILENAME).exists()
    assert not (project / "AGENTS.md").exists()
    assert not (root / "plugins").exists()
    assert f"would write: {root / 'role-guard.yaml'}" in out
    assert 'profiles: ["shop"]' in out
    assert 'operator_profiles: ["default", "ops"]' in out
    assert f"would write: {root / '.agents' / 'builder' / 'SOUL.md'}" in out
    assert f"would write: {project / 'AGENTS.md'}" in out
    assert "main" in out
    assert "next steps" in out
    assert "hermes gate keygen" in out
    assert "hermes plugins install --no-enable snailsmial/hermes-interlock#worktree-gate" in out
    assert "hermes plugins install --no-enable snailsmial/hermes-interlock#role-guard" in out
    assert out.strip().splitlines()[-1].strip() == "hermes plugins enable role-guard"


def test_cli_apply_writes_tree_and_second_apply_changes_nothing(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin
    import yaml

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    args = _init_args(root, project, *_mapped_args(), "--apply")
    first = plugin.main(args)
    out, err = capsys.readouterr()
    assert first == 0, err
    config = root / "role-guard.yaml"
    assert config.is_file()
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["roles"]["builder"]["profiles"] == ["shop"]
    assert data["operator_profiles"] == ["default", "ops"]
    assert (root / ".agents" / "builder" / "SOUL.md").is_file()
    assert (root / ".agents" / "builder" / "role-guard.fragment.yaml").is_file()
    assert (project / "AGENTS.md").is_file()
    assert f"wrote: {config}" in out
    snapshot = _snapshot(root), _snapshot(project)

    second = plugin.main(args)
    out2, err2 = capsys.readouterr()
    assert second == 0, err2
    assert (_snapshot(root), _snapshot(project)) == snapshot
    assert "wrote:" not in out2
    assert f"kept: {config}" in out2
    assert "(identical to proposed content)" in out2


def test_cli_apply_preserves_operator_edits_and_prints_config_diff(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    args = _init_args(root, project, *_mapped_args(), "--apply")
    assert plugin.main(args) == 0
    capsys.readouterr()
    config = root / "role-guard.yaml"
    edit = config.read_text(encoding="utf-8") + "# operator edit\n"
    config.write_text(edit, encoding="utf-8")
    contract = project / "AGENTS.md"
    contract.write_text("operator contract\n", encoding="utf-8")

    assert plugin.main(args) == 0
    out, _ = capsys.readouterr()
    assert config.read_text(encoding="utf-8") == edit
    assert contract.read_text(encoding="utf-8") == "operator contract\n"
    assert f"kept: {config}" in out
    assert "@@" in out and "# operator edit" in out


def test_cli_existing_config_is_never_overwritten_even_with_different_mappings(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, profiles=("shop", "ops", "look"))
    config = root / "role-guard.yaml"
    existing = (
        "roles:\n"
        "  scout:\n"
        '    profiles: ["look"]\n'
        "    mode: rw\n"
        "    scratch_only: true\n"
        "    allow_push: false\n"
        "    worktree_boundary: false\n"
    )
    config.write_text(existing, encoding="utf-8")
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--apply"))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert config.read_text(encoding="utf-8") == existing
    assert "@@" in out


def test_cli_apply_without_mapping_fails_and_lists_host_profiles(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, profiles=("shop", "alpha"))
    before = _snapshot(root)
    code = plugin.main(_init_args(root, project, "--apply"))
    out, err = capsys.readouterr()
    assert code == 2
    assert "no role mappings" in err
    assert "shop" in err and "alpha" in err
    assert _snapshot(root) == before
    assert not (project / "AGENTS.md").exists()


def test_cli_unmapped_profile_is_named_before_the_enable_command(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, profiles=("shop", "ops", "rogue"))
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--apply"))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "unmapped profile(s): rogue" in out
    assert out.index("rogue") < out.index("hermes plugins enable role-guard")
    assert out.strip().splitlines()[-1].strip() == "hermes plugins enable role-guard"


def test_cli_never_executes_install_keygen_or_enable(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)

    def boom(*_args, **_kwargs):
        raise AssertionError("flow init must not run external commands")

    monkeypatch.setattr(host_setup.subprocess, "run", boom)
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    capsys.readouterr()
    snapshot = _snapshot(root)
    assert plugin.main(_init_args(root, project, *_mapped_args())) == 0
    capsys.readouterr()
    assert _snapshot(root) == snapshot


def test_cli_unsupported_platform_stops_before_preview(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, platform="freebsd14")
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--apply"))
    out, err = capsys.readouterr()
    assert code == 2
    assert "unsupported platform" in err and "freebsd14" in err
    assert "next steps" not in out
    assert not (root / "role-guard.yaml").exists()
    assert not (project / "AGENTS.md").exists()


def test_cli_outdated_hermes_stops_and_writes_nothing(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, hermes_version="0.23.5")
    before = _snapshot(root)
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--apply"))
    out, err = capsys.readouterr()
    assert code == 2
    assert "0.23.5" in err and ">=0.23.6" in err
    assert "next steps" not in out
    assert _snapshot(root) == before


def test_cli_invalid_map_fails_before_writing(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    before = _snapshot(root)
    code = plugin.main(_init_args(root, project, "--map", "janitor=shop", "--apply"))
    out, err = capsys.readouterr()
    assert code == 2
    assert "janitor" in err
    assert out == ""
    assert _snapshot(root) == before


def test_cli_apply_never_writes_through_a_dangling_symlink(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    outside = tmp_path / "outside.yaml"
    config = root / "role-guard.yaml"
    config.symlink_to(outside)
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--apply"))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert config.is_symlink()
    assert not outside.exists()
    assert f"kept: {config}" in out


def test_cli_check_reports_ready_after_apply_and_never_writes(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    capsys.readouterr()
    snapshot = _snapshot(root), _snapshot(project)
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "ready: platform" in out
    assert "ready: hermes" in out
    assert "ready: git" in out
    assert "ready: role-guard.yaml" in out
    assert "ready: profiles" in out
    assert "result: ready" in out
    assert (_snapshot(root), _snapshot(project)) == snapshot


def test_cli_check_not_ready_without_config_or_mappings(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    _fake_host(monkeypatch, root, profiles=("shop",))
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 1
    assert "not ready: role-guard.yaml" in out
    assert "not ready: profiles" in out
    assert "result: not ready" in out
    assert "hermes plugins install" not in out


def test_cli_check_names_unmapped_profiles_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    capsys.readouterr()
    rogue = root / "profiles" / "rogue"
    rogue.mkdir()
    (rogue / "config.yaml").write_text("{}\n", encoding="utf-8")
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 1
    assert "not ready: profiles" in out
    assert "unmapped profile(s): rogue" in out
    assert "result: not ready" in out


def test_cli_check_ignores_an_empty_profile_directory(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    capsys.readouterr()
    (root / "profiles" / "ghost").mkdir()
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "ready: profiles" in out
    assert "ghost" not in out
    assert "result: ready" in out


def test_cli_check_accepts_a_hand_edited_block_style_config(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    _fake_host(monkeypatch, root, profiles=("shop",))
    (root / "role-guard.yaml").write_text(
        "roles:\n  builder:\n    profiles:\n      - shop\n    mode: rw\noperator_profiles:\n  - default\n",
        encoding="utf-8",
    )
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "ready: profiles" in out
    assert "result: ready" in out


def test_cli_check_unsupported_platform_exits_nonzero(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, platform="freebsd14")
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 1
    assert "not ready: platform" in out and "freebsd14" in out
    assert "result: not ready" in out


def test_cli_check_uses_flags_when_config_is_absent_to_report_mapping_gaps(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    _fake_host(monkeypatch, root, profiles=("shop", "ops"))
    code = plugin.main(
        [
            "init",
            "--check",
            "--hermes-root",
            str(root),
            "--map",
            "builder=shop",
            "--operator",
            "ops",
            "--operator",
            "default",
        ]
    )
    out, err = capsys.readouterr()
    assert code == 1
    assert "not ready: role-guard.yaml" in out
    assert "ready: profiles" in out


def test_cli_default_profile_is_reported_unmapped_before_enable_and_blocks_check(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, profiles=("shop", "ops"))
    args = _init_args(root, project, "--map", "builder=shop", "--operator", "ops", "--apply")
    code = plugin.main(args)
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "unmapped profile(s): default" in out
    assert out.index("unmapped profile(s): default") < out.index("hermes plugins enable role-guard")
    assert out.strip().splitlines()[-1].strip() == "hermes plugins enable role-guard"
    check = plugin.main(["init", "--check", "--hermes-root", str(root)])
    check_out, _ = capsys.readouterr()
    assert check == 1
    assert "not ready: profiles" in check_out
    assert "unmapped profile(s): default" in check_out
    assert "result: not ready" in check_out


def test_cli_without_hermes_on_path_refuses_deterministically(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(host_setup.sys, "platform", "linux")
    monkeypatch.setattr(host_setup.shutil, "which", lambda _name: None)
    code = plugin.main(_init_args(root, project, "--map", "builder=shop", "--apply"))
    out, err = capsys.readouterr()
    assert code == 2
    assert "hermes" in err
    assert "next steps" not in out
    assert _snapshot(root) == {}
    assert not (project / "AGENTS.md").exists()


def test_cli_validates_roles_before_preflight(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(host_setup.sys, "platform", "linux")
    monkeypatch.setattr(host_setup.shutil, "which", lambda _name: None)
    code = plugin.main(["init", "--hermes-root", str(root), "--project", str(project), "--roles", "juggler"])
    out, err = capsys.readouterr()
    assert code == 2
    assert "juggler" in err
    assert out == ""
    assert _snapshot(root) == {}


def test_cli_preview_prints_role_contract_destination_for_each_mapped_profile(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root, profiles=("check", "ops"))
    code = plugin.main(
        [
            "init",
            "--hermes-root",
            str(root),
            "--project",
            str(project),
            "--roles",
            "builder",
            "reviewer",
            "--map",
            "builder=default",
            "--map",
            "reviewer=check",
            "--operator",
            "ops",
        ]
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "profile contract placement" in out
    assert "never overwrite an existing profile SOUL.md" in out
    builder_source = root / ".agents" / "builder" / "SOUL.md"
    reviewer_source = root / ".agents" / "reviewer" / "SOUL.md"
    assert f"builder -> default: copy {builder_source} to {root / 'SOUL.md'}" in out
    assert f"reviewer -> check: copy {reviewer_source} to {root / 'profiles' / 'check' / 'SOUL.md'}" in out
    assert not (root / "SOUL.md").exists()
    assert not (root / "profiles" / "check" / "SOUL.md").exists()
    assert not (root / "profiles" / "ops" / "SOUL.md").exists()


def test_cli_apply_never_creates_or_overwrites_profile_soul(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    existing = root / "profiles" / "shop" / "SOUL.md"
    existing.write_text("operator persona\n", encoding="utf-8")
    code = plugin.main(_init_args(root, project, *_mapped_args(), "--apply"))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert existing.read_text(encoding="utf-8") == "operator persona\n"
    assert not (root / "profiles" / "ops" / "SOUL.md").exists()
    source = root / ".agents" / "builder" / "SOUL.md"
    assert source.is_file()
    assert f"copy {source} to {existing}" not in out
    assert f"builder -> shop: {existing} exists without the builder contract" in out
    assert f"merge {source} into it" in out


def test_following_printed_copy_step_puts_role_contract_in_profile_soul(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin
    import scaffold

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    out, _ = capsys.readouterr()
    source = root / ".agents" / "builder" / "SOUL.md"
    destination = root / "profiles" / "shop" / "SOUL.md"
    assert f"builder -> shop: copy {source} to {destination}" in out
    destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    assert destination.read_text(encoding="utf-8") == scaffold.render_soul("builder")


def test_cli_check_profile_soul_is_nonblocking_and_reports_missing_then_matching(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    capsys.readouterr()
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "not ready: profile SOUL.md" in out
    assert str(root / "profiles" / "shop" / "SOUL.md") in out
    assert "result: ready" in out

    destination = root / "profiles" / "shop" / "SOUL.md"
    destination.write_text((root / ".agents" / "builder" / "SOUL.md").read_text(encoding="utf-8"), encoding="utf-8")
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "ready: profile SOUL.md" in out
    assert "result: ready" in out


def test_cli_check_existing_different_profile_soul_is_nonblocking_and_unchanged(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    destination = root / "profiles" / "shop" / "SOUL.md"
    destination.write_text("custom persona\n", encoding="utf-8")
    assert plugin.main(_init_args(root, project, *_mapped_args(), "--apply")) == 0
    capsys.readouterr()
    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "not ready: profile SOUL.md" in out
    assert "differs" in out
    assert "result: ready" in out
    assert destination.read_text(encoding="utf-8") == "custom persona\n"


def test_profile_soul_check_is_marked_nonblocking(tmp_path):
    root = tmp_path / "hermes"
    root.mkdir()
    (root / host_setup.CONFIG_FILENAME).write_text(
        host_setup.render_config({"builder": ("shop",)}, ("default",)),
        encoding="utf-8",
    )
    host = _host(
        config_path=root / host_setup.CONFIG_FILENAME,
        config_exists=True,
        profiles=("default", "shop"),
    )
    checks = {check.name: check for check in host_setup.check_items(host)}
    assert checks["profile SOUL.md"].blocking is False
    assert checks["profile SOUL.md"].ready is False


@pytest.mark.parametrize("profile", ["shop", "default"])
def test_seeded_profile_soul_prints_merge_step_and_merged_file_is_ready(tmp_path, monkeypatch, capsys, profile):
    import kanban_ops_plugin as plugin
    import scaffold

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    destination = root / "SOUL.md" if profile == "default" else root / "profiles" / profile / "SOUL.md"
    seeded = "# Default persona\nYou are Hermes.\n"
    destination.write_text(seeded, encoding="utf-8")
    if profile == "default":
        mapped = ["--map", "builder=default", "--operator", "shop", "--operator", "ops"]
    else:
        mapped = _mapped_args()
    args = _init_args(root, project, *mapped)
    source = root / ".agents" / "builder" / "SOUL.md"

    code = plugin.main(args)
    out, err = capsys.readouterr()
    assert code == 0, err
    assert f"{profile}: copy {source} to {destination}" not in out
    assert f"builder -> {profile}: {destination} exists without the builder contract" in out
    assert f"merge {source} into it" in out
    assert destination.read_text(encoding="utf-8") == seeded

    code = plugin.main([*args, "--apply"])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert destination.read_text(encoding="utf-8") == seeded

    contract = source.read_text(encoding="utf-8")
    destination.write_text(destination.read_text(encoding="utf-8") + "\n" + contract, encoding="utf-8")

    code = plugin.main(args)
    out, err = capsys.readouterr()
    assert code == 0, err
    assert f"builder -> {profile}: {destination} already contains the builder contract; nothing to do" in out

    code = plugin.main(["init", "--check", "--hermes-root", str(root)])
    out, err = capsys.readouterr()
    assert code == 0, (out, err)
    assert "ready: profile SOUL.md" in out
    assert "result: ready" in out
    merged = destination.read_text(encoding="utf-8")
    assert merged.startswith(seeded)
    assert scaffold.render_soul("builder") in merged


def test_profile_soul_check_accepts_merged_contract_and_tracks_source_edits(tmp_path):
    root = tmp_path / "hermes"
    root.mkdir()
    (root / host_setup.CONFIG_FILENAME).write_text(
        host_setup.render_config({"builder": ("shop",)}, ("default", "ops")),
        encoding="utf-8",
    )
    source = root / ".agents" / "builder" / "SOUL.md"
    source.parent.mkdir(parents=True)
    contract = "custom contract line\n"
    source.write_text(contract, encoding="utf-8")
    destination = root / "profiles" / "shop" / "SOUL.md"
    destination.parent.mkdir(parents=True)
    destination.write_text("persona\n\n" + contract + "\ntrailer\n", encoding="utf-8")
    host = _host(
        config_path=root / host_setup.CONFIG_FILENAME,
        config_exists=True,
        profiles=("default", "ops", "shop"),
    )
    checks = {check.name: check for check in host_setup.check_items(host)}
    assert checks["profile SOUL.md"].ready is True
    assert "contain" in checks["profile SOUL.md"].reason

    destination.write_text("persona\n\ndifferent contract\n", encoding="utf-8")
    checks = {check.name: check for check in host_setup.check_items(host)}
    assert checks["profile SOUL.md"].ready is False
    assert str(source) in checks["profile SOUL.md"].reason
    assert "differs from" in checks["profile SOUL.md"].reason


def test_placement_flags_missing_source_when_mapped_role_is_not_scaffolded(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    code = plugin.main(
        _init_args(
            root,
            project,
            "--map",
            "builder=shop",
            "--map",
            "reviewer=ops",
            "--operator",
            "default",
        )
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    missing = root / ".agents" / "reviewer" / "SOUL.md"
    assert f"copy {missing}" not in out
    assert f"reviewer -> ops: contract source {missing} is missing" in out


def test_readme_documents_windows_as_a_pilot():
    text = (host_setup.PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    lowered = text.lower()
    assert "windows" in lowered
    assert "win32" in lowered
    assert "pilot" in lowered
    assert "git for windows" in lowered


def test_next_step_lines_name_the_real_repository_and_match_the_readme():
    lines = host_setup.next_step_lines()
    assert lines == (
        "hermes plugins install --no-enable snailsmial/hermes-interlock#worktree-gate",
        "hermes plugins install --no-enable snailsmial/hermes-interlock#role-guard",
        "hermes plugins enable worktree-gate",
        "hermes gate keygen",
        "hermes plugins enable role-guard",
    )


def test_read_config_mappings_accepts_custom_role_names():
    mappings, operators = host_setup.read_config_mappings(
        "roles:\n  tinkerer:\n    profiles: [shop]\n    mode: rw\noperator_profiles: [ops]\n"
    )
    assert mappings == {"tinkerer": ("shop",)}
    assert operators == ("ops",)


def test_cli_check_reports_impossible_yaml_date_as_not_ready(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    root.mkdir(parents=True, exist_ok=True)
    config = root / host_setup.CONFIG_FILENAME
    config.write_text(
        "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\noperator_profiles: []\nx: 2026-13-45\n",
        encoding="utf-8",
    )
    code = plugin.main(["init", "--check", "--hermes-root", str(root), "--project", str(project)])
    out, err = capsys.readouterr()
    assert code == 1
    assert "not ready:" in out
    assert "result: not ready" in out
    assert "ValueError" not in err
    assert "Traceback" not in out


def test_cli_preview_reports_unreadable_utf16_config_without_traceback(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    root.mkdir(parents=True, exist_ok=True)
    config = root / host_setup.CONFIG_FILENAME
    config.write_bytes(
        "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\noperator_profiles: []\n".encode("utf-16")
    )
    code = plugin.main(_init_args(root, project, *_mapped_args()))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "cannot read existing" in out
    assert "UnicodeDecodeError" not in err
    assert "Traceback" not in out


def test_cli_check_reports_utf16_config_not_ready_without_traceback(tmp_path, monkeypatch, capsys):
    import kanban_ops_plugin as plugin

    root = tmp_path / "hermes"
    project = tmp_path / "project"
    project.mkdir()
    _fake_host(monkeypatch, root)
    root.mkdir(parents=True, exist_ok=True)
    config = root / host_setup.CONFIG_FILENAME
    config.write_bytes(
        "roles:\n  builder:\n    profiles: [shop]\n    mode: rw\noperator_profiles: []\n".encode("utf-16")
    )
    code = plugin.main(["init", "--check", "--hermes-root", str(root), "--project", str(project)])
    out, err = capsys.readouterr()
    assert code == 1
    assert "not ready:" in out
    assert "cannot read" in out
    assert "result: not ready" in out
    assert "UnicodeDecodeError" not in err
    assert "Traceback" not in out


@pytest.mark.parametrize("runners", [["verify"], {"hermes": "gate"}, {"hermes": [""]}, {"": ["gate"]}])
@pytest.mark.parametrize("legacy", [False, True])
def test_check_rejects_the_runner_shapes_role_guard_rejects(runners, legacy):
    if legacy:
        data = {"worker_profiles": ["reviewer"], "reviewer_allowed_runners": runners}
    else:
        data = {"roles": {"reviewer": {"profiles": ["r"], "mode": "readonly", "allowed_runners": runners}}}
    with pytest.raises(host_setup.SetupError, match="allowed_runners"):
        host_setup.read_config_mappings(json.dumps(data))
