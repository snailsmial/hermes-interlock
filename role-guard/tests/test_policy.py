from pathlib import Path

import pytest
from policy import Config, Policy
from roleguard_support import REVIEWER_RUNNERS, make_policy, make_role_policy


def test_approve_merge_is_operator_only(host):
    pol = make_policy(host)
    decision = pol.evaluate("terminal", {"command": "hermes gate approve-merge --board demo --task t"}, "builder")
    assert decision.code == "OPERATOR_ACTION"


def test_env_override_blocked(host):
    pol = make_policy(host)
    decision = pol.evaluate("terminal", {"command": "FLOW_GUARD_DISABLE=1 git status"}, "builder")
    assert decision.code == "ENV_OVERRIDE"


def test_kill_switch_does_not_skip_tier_one(host):
    pol = make_policy(host)
    assert pol.evaluate(
        "terminal", {"command": "git push origin main"}, "builder", env={"ROLE_GUARD_DISABLE": "1"}
    ).allowed
    assert (
        pol.evaluate(
            "terminal", {"command": "hermes-gate approve-merge --task t"}, "builder", env={"ROLE_GUARD_DISABLE": "1"}
        ).code
        == "OPERATOR_ACTION"
    )


def test_contract_and_shared_config_are_protected(host):
    root, _, _ = host
    pol = make_policy(host)
    for name in ("kanban/boards/demo/orchestration.json", "role-guard.yaml", "worktree-gate.yaml"):
        decision = pol.evaluate("write_file", {"path": str(root / name)}, "builder")
        assert decision.code == "CONTROL_WRITE", name


def test_gate_code_is_protected(host):
    root, _, _ = host
    pol = make_policy(host)
    decision = pol.evaluate("write_file", {"path": str(root / "plugins" / "role-guard" / "policy.py")}, "builder")
    assert decision.code == "CONTROL_CODE"


def test_workspace_is_not_blocked_by_control_patterns(host):
    _, ws, _ = host
    pol = make_policy(host)
    assert pol.evaluate("write_file", {"path": str(ws / "src" / "app.py")}, "builder").allowed


def test_operator_profile_can_edit_hermes_tree(host):
    root, _, _ = host
    pol = make_policy(host)
    assert pol.evaluate("write_file", {"path": str(root / "skills" / "s" / "SKILL.md")}, "default").allowed
    manifest = str(root / "kanban/boards/demo/orchestration.json")
    assert pol.evaluate("write_file", {"path": manifest}, "default").code == "CONTROL_WRITE"


def test_orchestrator_is_docs_only(host, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pol = make_policy(host)
    assert pol.evaluate("write_file", {"path": ".planning/plan.md"}, "orchestrator").allowed
    assert pol.evaluate("write_file", {"path": "src/app.py"}, "orchestrator").code == "DOCS_ONLY"


def test_reviewer_is_read_only(host):
    pol = make_policy(host)
    assert pol.evaluate("write_file", {"path": "/tmp/x"}, "reviewer").code in {"READONLY_PROFILE", "SCRATCH_ONLY"}


def test_reviewer_runner_allowlist(host):
    pol = make_policy(host)
    assert pol.evaluate("terminal", {"command": "hermes-gate verify hygiene-unit"}, "reviewer").allowed
    assert pol.evaluate("terminal", {"command": "hermes-gate reclaim --apply"}, "reviewer").code == "RUNNER_DENIED"
    assert pol.evaluate("terminal", {"command": "git commit -m x"}, "reviewer").code == "RUNNER_DENIED"


def test_reviewer_default_allowlist_allows_hermes_gate_review_commands(host):
    pol = make_policy(host)
    for binary in ("hermes gate", "hermes-gate"):
        for sub in ("verify", "collect", "review-run"):
            command = f"{binary} {sub} t1"
            assert pol.evaluate("terminal", {"command": command}, "reviewer").allowed, command
        assert pol.evaluate("terminal", {"command": f"{binary} keygen"}, "reviewer").code == "RUNNER_DENIED"
        assert pol.evaluate("terminal", {"command": f"{binary} approve-merge t1"}, "reviewer").code == (
            "OPERATOR_ACTION"
        )


def test_reviewer_shell_pipelines_with_redirects_are_allowed(host):
    pol = make_policy(host)
    for command in ("git status 2>&1", "ls 2>&1 | head"):
        assert pol.evaluate("terminal", {"command": command}, "reviewer").allowed, command


def test_reviewer_cannot_write_with_redirect_ampersand_file(host):
    """`>& file` writes a file; the read-only reviewer may not run it."""
    root, ws, _ = host
    pol = make_policy(host)
    for command in (
        f"echo x >& {root / 'role-guard.yaml'}",
        "echo x >&src/app.py",
        "git diff >& src/app.py",
    ):
        decision = pol.evaluate("terminal", {"command": command, "workdir": str(ws)}, "reviewer")
        assert decision.blocked, command


def test_operator_redirect_ampersand_to_control_file_is_control_write(host):
    root, _, _ = host
    pol = make_policy(host)
    decision = pol.evaluate("terminal", {"command": f"echo x >& {root / 'role-guard.yaml'}"}, "default")
    assert decision.code == "CONTROL_WRITE"


def test_escaped_redirect_does_not_hide_a_push(host):
    pol = make_policy(host)
    for command in ("echo \\>& git push", "echo \\<& git push"):
        assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


def test_escaped_redirect_does_not_hide_reviewer_commands(host):
    pol = make_policy(host)
    for command in ("echo \\>& rm -rf src", "echo \\>& make deploy"):
        assert pol.evaluate("terminal", {"command": command}, "reviewer").blocked, command


def test_backslash_newline_does_not_hide_a_push(host):
    pol = make_policy(host)
    for command in ("true && \\\ngit push", "true && \\\n  git push"):
        assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


def test_backslash_newline_does_not_hide_env_override(host):
    pol = make_policy(host)
    for command in (
        "true && \\\nexport HERMES_KANBAN_DB=x",
        "true && \\\n  ROLE_GUARD_DISABLE=1 git status",
    ):
        assert pol.evaluate("terminal", {"command": command}, "builder").code == "ENV_OVERRIDE", command


def test_redirect_after_fd_duplication_is_a_control_write(host):
    root, _, _ = host
    pol = make_policy(host)
    target = root / "role-guard.yaml"
    for command in (f"echo x 2>&1>{target}", f"echo x >&2>{target}", f"echo x 2>&->{target}"):
        for profile in ("builder", "default"):
            assert pol.evaluate("terminal", {"command": command}, profile).code == "CONTROL_WRITE", (
                command,
                profile,
            )


def test_reviewer_cannot_write_through_metacharacter_redirect_target(host):
    """A redirect target starting with a backtick or `(` is still a write."""
    _, ws, _ = host
    commands = (
        "echo x >`echo src/app.py`",
        "git diff > >(tee src/app.py)",
        "echo x >&`echo src/app.py`",
        "git diff >& >(tee src/app.py)",
    )
    reviewer_roles = (
        {"reviewer": {"profiles": ["reviewer"], "mode": "readonly"}},
        {"reviewer": {"profiles": ["reviewer"], "mode": "readonly", "allowed_runners": REVIEWER_RUNNERS}},
    )
    for roles in reviewer_roles:
        pol = make_role_policy(host, roles=roles)
        for command in commands:
            decision = pol.evaluate("terminal", {"command": command, "workdir": str(ws)}, "reviewer")
            assert decision.blocked, (command, decision)


def test_comment_with_trailing_backslash_does_not_hide_a_push(host):
    pol = make_policy(host)
    command = "echo \\a # note \\\ngit push"
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED"


def test_comment_with_trailing_backslash_does_not_hide_env_override(host):
    pol = make_policy(host)
    command = "echo \\a # note \\\nexport HERMES_KANBAN_DB=x"
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "ENV_OVERRIDE"


def test_escaped_hash_does_not_hide_a_push(host):
    pol = make_policy(host)
    for command in ("echo \\ #; git push", "echo \\;#; git push", "echo a\\\n#; git push"):
        assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


def test_escaped_hash_does_not_hide_env_override(host):
    pol = make_policy(host)
    command = "echo \\ #; export HERMES_KANBAN_DB=x"
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "ENV_OVERRIDE"


def test_escaped_hash_does_not_hide_reviewer_command(host):
    pol = make_policy(host)
    command = "echo \\ #; rm -rf src"
    assert pol.evaluate("terminal", {"command": command}, "reviewer").blocked


def test_escaped_quotes_in_string_do_not_hide_a_push(host):
    pol = make_policy(host)
    for command in (
        'git commit -m "fix \\"foo\\"" && git push',
        'git commit -m "fix \\"foo\\" bar" && git push',
        'echo "a\\\\" ; git push',
        "echo 'a\\' ; git push",
        "echo $'a\\'b\\'c' ; git push",
        "echo $$'a\\' ; git push",
        'echo "a\\" #"; git push',
    ):
        assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


def test_escaped_quotes_in_string_do_not_hide_env_override(host):
    pol = make_policy(host)
    command = 'echo "say \\"hi\\"" ; export HERMES_KANBAN_DB=x'
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "ENV_OVERRIDE"


def test_escaped_quotes_in_string_do_not_hide_reviewer_command(host):
    pol = make_policy(host)
    command = 'echo "say \\"hi\\"" ; rm -rf src'
    assert pol.evaluate("terminal", {"command": command}, "reviewer").blocked


def test_gated_title(host):
    pol = make_policy(host)
    assert pol.evaluate("kanban_create", {"title": "Harvest: merge cards"}, "orchestrator").code == "TITLE_GATED"


def test_protected_read_pattern(host):
    root, _, _ = host
    pol = make_policy(host, protected_read_patterns=[r"receipt\.key$"])
    assert pol.evaluate("read_file", {"path": str(root / "receipt.key")}, "builder").code == "READ_BLOCKED"


# --------------------------------------------------------------- self-hosting
def test_own_source_tree_is_not_control_code(host):
    """Guard self-hosting: the engine's own module tree is not host control code.

    Anchoring matters: both trees sit under the hermes root here, so only the
    pattern anchor (not the workspace exemption) keeps the repo writable.
    """
    root, _, _ = host
    pol = make_policy(host)
    repo = root / "repos" / "hermes-interlock"
    for rel in (
        "worktree-gate/worktree_gate/cli.py",
        "worktree-gate/worktree_gate/schemas/overlay.schema.json",
        "role-guard/policy.py",
        "role-guard/tests/test_policy.py",
    ):
        path = str(repo / rel)
        assert pol.pattern_hit(path, "code") == "", rel
        assert pol.pattern_hit(path, "worker") == "", rel


def test_host_installed_paths_stay_protected(host):
    root, _, _ = host
    pol = make_policy(host)
    cases = (
        ("plugins/role-guard/policy.py", "code"),
        ("plugins/worktree-gate/worktree_gate/cli.py", "code"),
        ("bin/hermes-gate", "code"),
        ("plugins/worktree_gate/cli.py", "code"),
        ("scripts/orchestration_control.py", "code"),
        ("plugins/role-guard/policy.py", "worker"),
        ("bin/hermes-gate", "worker"),
        ("schemas/overlay.v2.schema.json", "worker"),
        ("config.yaml", "worker"),
    )
    for rel, kind in cases:
        assert pol.pattern_hit(str(root / rel), kind), (rel, kind)


def test_builder_worktree_edits_to_own_module_are_allowed(repo_host):
    """Regression: a builder editing this repo's worktree-gate module is not blocked."""
    _, ws, _ = repo_host
    pol = make_policy(repo_host)
    target = ws / "worktree-gate" / "worktree_gate" / "cli.py"
    assert pol.evaluate("write_file", {"path": str(target)}, "builder").allowed
    assert pol.evaluate("terminal", {"command": f"printf x > {target}"}, "builder").allowed


def test_patterns_are_configurable_and_root_anchored(host):
    root, _, _ = host
    pol = make_policy(host, worker_control_patterns=["{hermes_root}/secrets(?:/|$)"])
    assert pol.pattern_hit(str(root / "secrets" / "token"), "worker")
    assert pol.pattern_hit(str(root / "src" / "secrets" / "token"), "worker") == ""


def test_missing_roles_without_legacy_keys_is_config_invalid(tmp_path):
    cfg = Config.from_mapping({"enabled": True})
    assert [error.code for error in cfg.config_errors] == ["CONFIG_INVALID"]
    pol = Policy(cfg, root=tmp_path, env={"HERMES_KANBAN_WORKSPACE": str(tmp_path)})
    decision = pol.evaluate("read_file", {"path": str(tmp_path / "x")}, "builder")
    assert decision.code == "CONFIG_INVALID"
    assert decision.reason


@pytest.mark.parametrize("value", [[], "nope", 7])
def test_roles_must_be_a_mapping(tmp_path, value):
    cfg = Config.from_mapping({"roles": value, "operator_profiles": ["default"]})
    assert cfg.config_errors and cfg.config_errors[0].code == "CONFIG_INVALID"


# ------------------------------------------------- profile-home control paths
def test_profile_home_control_paths_stay_protected(profile_host):
    """``HERMES_HOME`` is normally a profile home; anchoring must cover it."""
    root, _, env = profile_host
    home = Path(env["HERMES_HOME"])
    pol = make_role_policy(profile_host)
    assert pol.root == root  # {hermes_root} is the host root, not the profile home
    cases = (
        ("plugins/role-guard/policy.py", "code"),
        ("plugins/worktree-gate/worktree_gate/cli.py", "code"),
        ("plugins/worktree_gate/cli.py", "code"),
        ("bin/hermes-gate", "code"),
        ("scripts/orchestration_control.py", "code"),
        ("plugins/role-guard/policy.py", "worker"),
        ("config.yaml", "worker"),
        ("SOUL.md", "worker"),
        ("bin/hermes-gate", "worker"),
        ("schemas/overlay.v2.schema.json", "worker"),
    )
    for rel, kind in cases:
        assert pol.pattern_hit(str(home / rel), kind), (rel, kind)


def test_profile_home_control_writes_are_denied(profile_host):
    """Tier 1 is the only check on terminal writes: a redirect to guard code is blocked."""
    _, ws, env = profile_host
    home = Path(env["HERMES_HOME"])
    pol = make_role_policy(profile_host)
    code = home / "plugins" / "role-guard" / "policy.py"
    assert pol.evaluate("write_file", {"path": str(code)}, "builder").code == "CONTROL_CODE"
    assert pol.evaluate("terminal", {"command": f"printf x > {code}"}, "builder").code == "CONTROL_CODE"
    # A role without the worktree boundary only meets the control patterns (tier 2).
    unbounded = make_role_policy(
        profile_host,
        roles={"builder": {"profiles": ["builder"], "mode": "rw", "worktree_boundary": False}},
    )
    for rel in ("config.yaml", "SOUL.md"):
        path = str(home / rel)
        assert unbounded.evaluate("write_file", {"path": path}, "builder").code == "CONTROL_WRITE", rel
    assert unbounded.evaluate("write_file", {"path": str(home / "bin" / "hermes-gate")}, "builder").code == (
        "CONTROL_CODE"
    )
    # the profile's own workspace stays writable
    assert pol.evaluate("write_file", {"path": str(ws / "src" / "app.py")}, "builder").allowed
    assert pol.evaluate("terminal", {"command": f"printf x > {ws / 'src' / 'app.py'}"}, "builder").allowed


def test_module_source_under_a_profile_home_is_not_control_code(profile_host):
    """Guard self-hosting also holds when the checkout lives under a profile home."""
    root, ws, _ = profile_host
    pol = make_role_policy(profile_host)
    repo = root / "profiles" / "builder" / "repos" / "hermes-interlock"
    for rel in ("worktree-gate/worktree_gate/cli.py", "role-guard/policy.py"):
        assert pol.pattern_hit(str(repo / rel), "code") == "", rel
        assert pol.pattern_hit(str(repo / rel), "worker") == "", rel
    assert pol.evaluate("write_file", {"path": str(ws / "worktree-gate" / "worktree_gate" / "cli.py")}, "builder")
