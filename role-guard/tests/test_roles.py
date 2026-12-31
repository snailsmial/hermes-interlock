"""M1: one ``role_of()`` resolution, roles from config, fail-closed unmapped profiles."""

from __future__ import annotations

import pytest
from policy import Config, Policy
from roleguard_support import LEGACY_KEYS, PLUGIN, ROLE_CONFIG, FakeCtx, make_policy, make_role_policy

# ------------------------------------------------------------------ role lookup


def test_profile_name_resolves_like_the_host_sources():
    assert PLUGIN.profile_name({"HERMES_HOME": "/home/u/.hermes/profiles/x"}) == "x"
    assert PLUGIN.profile_name({"HERMES_HOME": "/home/u/.hermes/profiles/x/"}) == "x"
    assert PLUGIN.profile_name({"HERMES_HOME": "/home/u/.hermes/profiles/x", "HERMES_PROFILE": "y"}) == "y"
    assert (
        PLUGIN.profile_name(
            {"HERMES_HOME": "/home/u/.hermes/profiles/x", "HERMES_PROFILE": "y", "HERMES_PROFILE_NAME": "z"}
        )
        == "z"
    )
    assert PLUGIN.profile_name({"HERMES_HOME": "/home/u/.hermes"}) == "default"
    assert PLUGIN.profile_name({}) == "default"
    # Only a direct child of the profiles root is a profile home.
    assert PLUGIN.profile_name({"HERMES_HOME": "/srv/profiles/ops"}) == "ops"
    assert PLUGIN.profile_name({"HERMES_HOME": "/srv/profiles/ops/.hermes"}) == "default"


def test_legacy_worker_profiles_only_does_not_make_default_an_operator(host):
    root, _, env = host
    cfg = Config.from_mapping({"worker_profiles": ["builder"], "scratch_roots": [env["TMPDIR"]]})
    assert not cfg.config_errors
    assert cfg.operator_profiles == ()
    pol = Policy(cfg, root=root, env=env)
    assert pol.evaluate("read_file", {"path": str(root / "x")}, "default").code == "UNMAPPED_PROFILE"


def test_roles_only_config_does_not_make_default_an_operator(tmp_path):
    cfg = Config.from_mapping({"roles": {"builder": {"profiles": ["builder"], "mode": "rw"}}})
    assert cfg.operator_profiles == ()
    pol = Policy(
        cfg,
        root=tmp_path,
        env={"HERMES_KANBAN_WORKSPACE": str(tmp_path), "TMPDIR": str(tmp_path / "tmp")},
    )
    assert pol.evaluate("read_file", {"path": "/tmp/x"}, "default").code == "UNMAPPED_PROFILE"


def test_roles_with_operator_profiles_do_not_warn_that_the_exemption_is_ignored(host):
    pol = make_role_policy(host)
    assert not any("operator_profiles" in message for message in pol.config.config_warnings)
    assert pol.is_operator("default")


def test_roles_come_from_config(host):
    pol = make_role_policy(host)
    assert pol.role_of("orchestrator").name == "orchestrator"
    assert pol.role_of("builder").name == "builder"
    assert pol.role_of("reviewer").name == "reviewer"
    assert pol.role_of("scout").name == "scout"
    # operator profiles are not roles: the role tier does not apply to them
    assert pol.is_operator("default")
    assert pol.role_of("default") is None


def test_foreign_profile_names_carry_roles(host):
    root, ws, env = host
    pol = make_role_policy(
        host,
        roles={
            "builder": {"profiles": ["codex", "claude-code"], "mode": "rw"},
            "reviewer": {"profiles": ["checker"], "mode": "readonly"},
        },
    )
    assert pol.role_of("codex").name == "builder"
    assert pol.role_of("claude-code").name == "builder"
    assert pol.role_of("checker").name == "reviewer"
    # no implicit profile -> role fallback: the profile name itself is not a role
    assert pol.role_of("builder") is None


def test_docs_only_role_is_denied_outside_its_globs(host, monkeypatch):
    _, ws, _ = host
    monkeypatch.chdir(ws)
    pol = make_role_policy(
        host, roles={"planner": {"profiles": ["codex"], "mode": "docs_only", "write_globs": [".planning/**"]}}
    )
    assert pol.evaluate("write_file", {"path": ".planning/plan.md"}, "codex").allowed
    assert pol.evaluate("write_file", {"path": "src/app.py"}, "codex").code == "DOCS_ONLY"


def test_reviewer_role_on_a_foreign_profile_name(host):
    _, ws, _ = host
    pol = make_role_policy(host, roles={"reviewer": {"profiles": ["checker"], "mode": "readonly"}})
    assert pol.evaluate("write_file", {"path": str(ws / "src" / "app.py")}, "checker").code == "READONLY_PROFILE"
    assert pol.evaluate("read_file", {"path": str(ws / "src" / "app.py")}, "checker").allowed
    assert pol.evaluate("terminal", {"command": "git commit -m x"}, "checker").code == "RUNNER_DENIED"


def test_operator_profile_is_unaffected_by_the_role_tier(host):
    root, _, _ = host
    pol = make_role_policy(host)
    assert pol.is_operator("default")
    assert pol.evaluate("write_file", {"path": str(root / "skills" / "s" / "SKILL.md")}, "default").allowed
    manifest = str(root / "kanban/boards/demo/orchestration.json")
    assert pol.evaluate("write_file", {"path": manifest}, "default").code == "CONTROL_WRITE"


# ------------------------------------------------------- unmapped profiles


def test_unmapped_profile_fails_closed(host):
    _, ws, _ = host
    pol = make_role_policy(host)
    decision = pol.evaluate("write_file", {"path": str(ws / "src" / "app.py")}, "coder")
    assert decision.code == "UNMAPPED_PROFILE"
    assert decision.reason  # the host drops empty messages
    assert "coder" in decision.reason


def test_unmapped_profile_is_not_killable(host):
    _, ws, _ = host
    pol = make_role_policy(host)
    disabled = {"ROLE_GUARD_DISABLE": "1", "FLOW_GUARD_DISABLE": "1"}
    for tool, args in (
        ("write_file", {"path": str(ws / "src" / "app.py")}),
        ("read_file", {"path": str(ws / "src" / "app.py")}),
        ("terminal", {"command": "git status"}),
    ):
        assert pol.evaluate(tool, args, "coder", env=disabled).code == "UNMAPPED_PROFILE"


def test_unmapped_policy_legacy_maps_to_worker_role(host):
    _, ws, _ = host
    pol = make_role_policy(
        host, unmapped_profile_policy="legacy", roles={"builder": {"profiles": ["builder"], "mode": "rw"}}
    )
    assert pol.role_of("coder").name == "worker"
    assert pol.evaluate("write_file", {"path": str(ws / "src" / "app.py")}, "coder").allowed


def test_warn_unmapped_policy_warns_and_still_denies(host):
    """`warn` is not a synonym for `legacy`: it reports the gap and keeps the gate shut."""
    pol = make_role_policy(host, unmapped_profile_policy="warn")
    assert any("unmapped_profile_policy" in message for message in pol.config.config_warnings)
    assert pol.role_of("coder") is None
    assert pol.evaluate("read_file", {"path": "/tmp/x"}, "coder").code == "UNMAPPED_PROFILE"


def test_kill_switch_still_covers_mapped_roles(host):
    pol = make_role_policy(host)
    assert pol.evaluate(
        "terminal", {"command": "git push origin main"}, "builder", env={"ROLE_GUARD_DISABLE": "1"}
    ).allowed


def test_implicit_worker_role_cannot_use_serena_mutators(host):
    """Advisory parity: the pre-M1 engine let only the builder profile edit symbols."""
    pol = make_policy(host, worker_profiles=["builder", "checker"])
    assert pol.evaluate("mcp__serena__replace_symbol_body", {"name_path": "x"}, "builder").allowed
    assert pol.evaluate("mcp__serena__replace_symbol_body", {"name_path": "x"}, "checker").code == "SERENA_WRITE"


def test_serena_writes_follow_the_role_mode(host):
    pol = make_role_policy(host)
    assert pol.evaluate("serena_replace_symbol", {"name_path": "x"}, "builder").allowed
    assert pol.evaluate("serena_replace_symbol", {"name_path": "x"}, "reviewer").code == "SERENA_WRITE"


# --------------------------------------------------------------- config errors


def test_missing_roles_and_no_legacy_keys_is_config_invalid(host):
    root, _, env = host
    pol = Policy(Config.from_mapping({"scratch_roots": [env["TMPDIR"]]}), root=root, env=env)
    first = pol.evaluate("read_file", {"path": str(root / "skills" / "s" / "SKILL.md")}, "builder")
    assert first.code == "CONFIG_INVALID"
    assert first.reason
    # fail-closed: the kill switch cannot open a half-understood policy
    assert (
        pol.evaluate("terminal", {"command": "git status"}, "builder", env={"ROLE_GUARD_DISABLE": "1"}).code
        == "CONFIG_INVALID"
    )


def test_duplicate_profile_across_roles_is_config_invalid():
    cfg = Config.from_mapping(
        {
            "roles": {
                "builder": {"profiles": ["codex"], "mode": "rw"},
                "reviewer": {"profiles": ["codex"], "mode": "readonly"},
            }
        }
    )
    assert [error.code for error in cfg.config_errors] == ["CONFIG_INVALID"]
    assert "codex" in cfg.config_errors[0].message


@pytest.mark.parametrize(
    "roles",
    [
        {"builder": {"profiles": ["codex"]}},
        {"builder": {"profiles": ["codex"], "mode": "superuser"}},
        {"builder": {"profiles": [], "mode": "rw"}},
        {"builder": {"profiles": ["codex"], "mode": "rw", "widening": True}},
    ],
)
def test_invalid_role_specs_are_config_errors(roles):
    cfg = Config.from_mapping({"roles": roles})
    assert cfg.config_errors
    assert cfg.config_errors[0].code == "CONFIG_INVALID"


def test_unknown_unmapped_policy_is_a_config_error():
    cfg = Config.from_mapping({**{"roles": ROLE_CONFIG["roles"]}, "unmapped_profile_policy": "whatever"})
    assert [error.code for error in cfg.config_errors] == ["CONFIG_INVALID"]


def test_empty_roles_fall_back_to_legacy_keys():
    cfg = Config.from_mapping({"roles": {}, **LEGACY_KEYS})
    assert not cfg.config_errors
    assert cfg.profile_roles["builder"] == "builder"


def test_unknown_keys_are_ignored_without_strict_config():
    cfg = Config.from_mapping({**ROLE_CONFIG, "unknown_key": 1})
    assert not cfg.config_errors


def test_strict_config_rejects_unknown_keys():
    cfg = Config.from_mapping({**ROLE_CONFIG, "strict_config": True, "unknown_key": 1})
    assert [error.code for error in cfg.config_errors] == ["CONFIG_INVALID"]
    assert "unknown_key" in cfg.config_errors[0].message


# ------------------------------------------------------------ role_overrides


def test_tightening_override_is_applied(host):
    _, ws, _ = host
    pol = make_role_policy(
        host,
        roles={"builder": {"profiles": ["codex"], "mode": "rw", "allow_push": True}},
        role_overrides={"codex": {"mode": "readonly", "allow_push": False}},
    )
    assert pol.evaluate("write_file", {"path": str(ws / "src" / "app.py")}, "codex").code == "READONLY_PROFILE"
    assert pol.evaluate("terminal", {"command": "git push origin main"}, "codex").code == "PUSH_BLOCKED"


def test_widening_mode_override_is_rejected():
    cfg = Config.from_mapping(
        {
            "roles": {"reviewer": {"profiles": ["checker"], "mode": "readonly"}},
            "role_overrides": {"checker": {"mode": "rw"}},
        }
    )
    assert [error.code for error in cfg.config_errors] == ["OVERRIDE_WIDENS"]


def test_widening_push_override_is_rejected():
    cfg = Config.from_mapping(
        {
            "roles": {"builder": {"profiles": ["codex"], "mode": "rw"}},
            "role_overrides": {"codex": {"allow_push": True}},
        }
    )
    assert [error.code for error in cfg.config_errors] == ["OVERRIDE_WIDENS"]


def test_override_for_unmapped_profile_is_rejected():
    cfg = Config.from_mapping(
        {
            "roles": {"builder": {"profiles": ["codex"], "mode": "rw"}},
            "role_overrides": {"stranger": {"mode": "readonly"}},
        }
    )
    assert [error.code for error in cfg.config_errors] == ["CONFIG_INVALID"]


def test_widening_override_blocks_every_tool_call(host):
    root, _, env = host
    cfg = Config.from_mapping(
        {
            "roles": {"reviewer": {"profiles": ["checker"], "mode": "readonly"}},
            "role_overrides": {"checker": {"mode": "rw"}},
            "scratch_roots": [env["TMPDIR"]],
        }
    )
    pol = Policy(cfg, root=root, env=env)
    assert pol.evaluate("read_file", {"path": str(root / "x")}, "checker").code == "OVERRIDE_WIDENS"


# ------------------------------------------------------------ legacy round trip


def test_legacy_keys_compile_the_default_mapping(tmp_path):
    cfg = Config.from_mapping(
        {"worker_profiles": ["orchestrator", "builder", "checker"], "operator_profiles": ["default"]}
    )
    assert not cfg.config_errors
    assert cfg.profile_roles["builder"] == "builder"
    assert cfg.profile_roles["checker"] == "worker"
    assert cfg.compiled_roles["worker"].mode == "rw"
    assert cfg.config_warnings  # names the replacement, once per load


def _case_matrix(root, ws, outside):
    return (
        ("write_file", {"path": str(ws / "src" / "app.py")}, "builder"),
        ("write_file", {"path": str(outside / "x.py")}, "builder"),
        ("write_file", {"path": str(root / "skills" / "s" / "SKILL.md")}, "builder"),
        ("write_file", {"path": str(root / "kanban" / "boards" / "demo" / "orchestration.json")}, "builder"),
        ("write_file", {"path": "src/app.py"}, "orchestrator"),
        ("write_file", {"path": ".planning/plan.md"}, "orchestrator"),
        ("write_file", {"path": str(ws / "src" / "app.py")}, "reviewer"),
        ("read_file", {"path": str(ws / "src" / "app.py")}, "reviewer"),
        ("write_file", {"path": str(outside / "x.py")}, "scout"),
        ("terminal", {"command": "git push origin main"}, "builder"),
        ("terminal", {"command": "hermes-gate verify hygiene-unit"}, "reviewer"),
        ("terminal", {"command": "hermes-gate reclaim --apply"}, "reviewer"),
        ("terminal", {"command": "git commit -m x"}, "reviewer"),
        ("terminal", {"command": "ls"}, "reviewer"),
        ("write_file", {"path": str(root / "skills" / "s" / "SKILL.md")}, "default"),
    )


def test_legacy_and_v2_configs_produce_identical_decisions(host, tmp_path, monkeypatch):
    root, ws, env = host
    monkeypatch.chdir(ws)
    outside = tmp_path / "outside"
    outside.mkdir()
    legacy = make_policy(host)
    v2 = make_role_policy(host)
    for tool, args, profile in _case_matrix(root, ws, outside):
        before = legacy.evaluate(tool, args, profile)
        after = v2.evaluate(tool, args, profile)
        assert (before.allowed, before.code) == (after.allowed, after.code), (tool, args, profile)


# ------------------------------------------------------------- hook behaviour


@pytest.fixture()
def hook(tmp_path, monkeypatch):
    monkeypatch.setattr(PLUGIN, "_policy", None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    return tmp_path


def test_read_settings_keeps_only_explicitly_set_keys(tmp_path, monkeypatch):
    """The host returns the caller's default for unset keys; those must not leak in."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert PLUGIN.read_settings(FakeCtx({})) == {}
    given = {"roles": {"builder": {"profiles": ["codex"], "mode": "rw"}}}
    assert PLUGIN.read_settings(FakeCtx(given)) == given


def test_hook_blocks_config_invalid_on_the_first_tool_call(hook, monkeypatch):
    ctx = FakeCtx({})
    PLUGIN.register(ctx)
    callback = ctx.hooks["pre_tool_call"]
    result = callback("read_file", {"path": str(hook / "x")})
    assert result is not None and result["action"] == "block"
    assert "CONFIG_INVALID" in result["message"]


def test_hook_compiles_the_legacy_mapping_only_when_the_keys_are_set(hook, monkeypatch):
    """A host that still carries worker_profiles/operator_profiles keeps today's mapping."""
    monkeypatch.setenv("HERMES_PROFILE", "builder")
    ws = hook / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(ws))
    ctx = FakeCtx({"worker_profiles": ["builder"], "operator_profiles": ["default"]})
    PLUGIN.register(ctx)
    callback = ctx.hooks["pre_tool_call"]
    assert callback("write_file", {"path": str(ws / "src" / "app.py")}) is None
    escaped = callback("write_file", {"path": str(hook / "elsewhere" / "x.py")})
    assert escaped is not None and "WORKSPACE_ESCAPE" in escaped["message"]


def test_host_proof_codex_mapped_to_builder_denies_docs_edit(hook, monkeypatch):
    """Host proof: config alone maps codex/claude-code to builder; no code change."""
    hermes = hook / "hermes"
    (hermes / "profiles" / "codex").mkdir(parents=True)
    ws = hook / "repo" / ".worktrees" / "t1"
    ws.mkdir(parents=True)
    docs = hook / "repo" / "docs"
    docs.mkdir(parents=True)
    (hermes / "role-guard.yaml").write_text(
        "\n".join(
            (
                "roles:",
                "  builder:",
                '    profiles: ["codex", "claude-code"]',
                "    mode: rw",
                "  reviewer:",
                '    profiles: ["checker"]',
                "    mode: readonly",
                'operator_profiles: ["default"]',
                "",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(ws))
    monkeypatch.setenv("HERMES_PROFILE", "codex")
    ctx = FakeCtx({})
    PLUGIN.register(ctx)
    callback = ctx.hooks["pre_tool_call"]

    denied = callback("write_file", {"path": str(docs / "ROADMAP.md")})
    assert denied is not None and denied["action"] == "block"
    assert "WORKSPACE_ESCAPE" in denied["message"]

    inside = callback("write_file", {"path": str(ws / "role-guard" / "policy.py")})
    assert inside is None

    # Same config, second host agent name: no code change, same decision.
    monkeypatch.setenv("HERMES_PROFILE", "claude-code")
    assert callback("write_file", {"path": str(docs / "ROADMAP.md")})["action"] == "block"


def test_hook_wraps_internal_errors_as_blocks(hook, monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "builder")
    ctx = FakeCtx({"roles": {"builder": {"profiles": ["builder"], "mode": "rw"}}, "operator_profiles": ["default"]})
    PLUGIN.register(ctx)
    callback = ctx.hooks["pre_tool_call"]

    def boom(*_args, **_kwargs):
        raise RuntimeError("policy exploded")

    monkeypatch.setattr(PLUGIN._policy, "evaluate", boom)
    result = callback("read_file", {"path": "/tmp/x"})
    assert result is not None and result["action"] == "block"


# ------------------------------------------------ fail-closed config handling
def test_quoted_yaml_booleans_do_not_widen_a_role(host):
    """`allow_push: "false"` is a deny: `bool("false")` used to compile it into a grant."""
    pol = make_role_policy(host, roles={"builder": {"profiles": ["builder"], "mode": "rw", "allow_push": "false"}})
    assert pol.config.config_errors == ()
    assert pol.config.compiled_roles["builder"].allow_push is False
    assert pol.evaluate("terminal", {"command": "git push origin main"}, "builder").code == "PUSH_BLOCKED"


def test_unparsable_boolean_is_a_config_error_not_a_truthy_default(host):
    pol = make_role_policy(host, roles={"builder": {"profiles": ["builder"], "mode": "rw", "allow_push": "maybe"}})
    assert [error.code for error in pol.config.config_errors] == ["CONFIG_INVALID"]
    assert pol.evaluate("read_file", {"path": "/tmp/x"}, "builder").code == "CONFIG_INVALID"


def test_list_settings_reject_a_bare_string(host):
    pol = make_role_policy(host, worker_control_patterns="orchestration.json$")
    assert any("worker_control_patterns" in error.message for error in pol.config.config_errors)
    assert pol.evaluate("read_file", {"path": "/tmp/x"}, "builder").code == "CONFIG_INVALID"


def test_readonly_role_may_not_allow_push(host):
    pol = make_role_policy(host, roles={"reviewer": {"profiles": ["reviewer"], "mode": "readonly", "allow_push": True}})
    assert any("cannot push" in error.message for error in pol.config.config_errors)


def test_git_global_options_do_not_bypass_the_push_gate(host):
    """`git -c ... push` and `FOO=1 git push` are the same push as `git push`."""
    pol = make_role_policy(host, roles={"builder": {"profiles": ["builder"], "mode": "rw"}})
    for command in (
        "git push origin main",
        "FOO=1 git push origin main",
        "git -c push.default=simple push origin main",
        "git -C . push origin main",
        "git --no-pager push",
    ):
        assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


def test_allow_push_is_honoured_next_to_an_allowlist(host):
    """`allow_push: true` used to be dead config whenever allowed_runners was set."""
    pol = make_role_policy(
        host,
        roles={
            "builder": {
                "profiles": ["builder"],
                "mode": "rw",
                "allow_push": True,
                "allowed_runners": {"hermes-gate": ["verify"]},
            }
        },
    )
    assert pol.evaluate("terminal", {"command": "git push origin main"}, "builder").allowed
    assert pol.evaluate("terminal", {"command": "hermes-gate verify hygiene-unit"}, "builder").allowed
    assert pol.evaluate("terminal", {"command": "rm -rf src"}, "builder").code == "RUNNER_DENIED"


def test_readonly_role_denies_shell_writes_and_code_tools(host):
    """A read-only mode that only checks write_file is a formality: the shell writes too."""
    _, ws, _ = host
    pol = make_role_policy(host, roles={"reviewer": {"profiles": ["reviewer"], "mode": "readonly"}})
    for command in (f"echo pwn > {ws / 'src' / 'app.py'}", "rm -rf src", "cat < x > out.txt"):
        denied = pol.evaluate("terminal", {"command": command, "workdir": str(ws)}, "reviewer")
        assert denied.code in {"READONLY_WRITE", "RUNNER_DENIED"}, command
    assert (
        pol.evaluate("execute_code", {"code": "open('/tmp/x','w').write('x')"}, "reviewer").code == "READONLY_PROFILE"
    )
    assert pol.evaluate("terminal", {"command": "git status"}, "reviewer").allowed
    for command in ("x=$(git log 2>&1)", "x=`git log 2>&1`"):
        assert pol.evaluate("terminal", {"command": command}, "reviewer").allowed, command


def test_roles_block_plus_legacy_keys_warns_about_the_dropped_mapping(host):
    pol = make_policy(host, roles={"builder": {"profiles": ["builder"], "mode": "rw"}})
    assert any("ignored because a roles block is present" in message for message in pol.config.config_warnings)
    assert pol.evaluate("read_file", {"path": "/tmp/x"}, "reviewer").code == "UNMAPPED_PROFILE"


def test_worker_profiles_as_a_string_names_the_type_error(host):
    pol = make_policy(host, worker_profiles="builder")
    assert any("worker_profiles must be a list of strings" in error.message for error in pol.config.config_errors)


def test_disabled_role_policy_still_enforces_tier_one(host):
    """`enabled: false` is the role tier's toggle, not the contract tier's."""
    root, _, _ = host
    pol = make_role_policy(host, enabled=False)
    assert pol.evaluate("terminal", {"command": "hermes-gate approve-merge --task t"}, "builder").code == (
        "OPERATOR_ACTION"
    )
    assert pol.evaluate(
        "write_file", {"path": str(root / "kanban/boards/demo/orchestration.json")}, "builder"
    ).code == ("CONTROL_WRITE")
    assert pol.evaluate("terminal", {"command": "git push origin main"}, "builder").allowed


def test_disabled_role_policy_is_the_escape_hatch_for_a_configless_host(tmp_path):
    """A host with no role config must be recoverable without a human editing files."""
    pol = Policy(Config.from_mapping({"enabled": False}), root=tmp_path, env={"HERMES_KANBAN_WORKSPACE": str(tmp_path)})
    assert pol.config.config_errors  # still CONFIG_INVALID for the role tier
    assert pol.evaluate("read_file", {"path": str(tmp_path / "x")}, "builder").allowed


# ------------------------------------------------ plugin-load failure modes
def test_unparsable_shared_yaml_still_installs_a_blocking_hook(hook, monkeypatch):
    """`yaml.YAMLError` is not a `ValueError`: this used to abort register() and drop the guard."""
    hermes = hook / "hermes"
    hermes.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    (hermes / "role-guard.yaml").write_text("roles: {builder: {profiles: [codex], mode: rw\n", encoding="utf-8")
    ctx = FakeCtx({})
    PLUGIN.register(ctx)
    result = ctx.hooks["pre_tool_call"]("read_file", {"path": str(hook / "x")})
    assert result is not None and result["action"] == "block"
    assert "CONFIG_INVALID" in result["message"]


def test_strict_config_sees_unknown_keys_in_the_shared_yaml(hook, monkeypatch):
    hermes = hook / "hermes"
    hermes.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    (hermes / "role-guard.yaml").write_text(
        "\n".join(
            (
                "strict_config: true",
                "roles:",
                "  builder:",
                "    profiles: [codex]",
                "    mode: rw",
                "role_override:",  # typo of role_overrides
                "  codex: {mode: readonly}",
                "",
            )
        ),
        encoding="utf-8",
    )
    ctx = FakeCtx({})
    PLUGIN.register(ctx)
    messages = [error.message for error in PLUGIN._policy.config.config_errors]
    assert any("role_override" in message for message in messages), messages
    assert ctx.hooks["pre_tool_call"]("read_file", {"path": str(hook / "x")})["action"] == "block"


def test_missing_shared_config_path_blocks_instead_of_falling_back_silently(hook, monkeypatch):
    hermes = hook / "hermes"
    hermes.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    ctx = FakeCtx({"shared_config_path": str(hook / "nope.yaml")})
    PLUGIN.register(ctx)
    result = ctx.hooks["pre_tool_call"]("read_file", {"path": str(hook / "x")})
    assert result is not None and "shared_config_path" in result["message"]


def test_invalid_regex_in_settings_blocks_instead_of_crashing_registration(hook, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(hook / "hermes"))
    ctx = FakeCtx(
        {
            "roles": {"builder": {"profiles": ["codex"], "mode": "rw"}},
            "worker_control_patterns": ["(unclosed"],
        }
    )
    PLUGIN.register(ctx)  # must not raise: raising here removes the guard entirely
    result = ctx.hooks["pre_tool_call"]("read_file", {"path": str(hook / "x")})
    assert result is not None and result["action"] == "block"
    assert "worker_control_patterns" in result["message"]
