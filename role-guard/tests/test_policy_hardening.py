"""GH #29-#34 and #36: role-guard policy and shell bypass regressions."""

from __future__ import annotations

import ntpath
import os

import policy as policy_module
import pytest
from roleguard_support import ROLE_CONFIG, make_role_policy


def _roles(**overrides):
    roles = {name: dict(spec) for name, spec in ROLE_CONFIG["roles"].items()}
    for name, spec in overrides.items():
        roles[name] = spec
    return roles


# --------------------------------------------------------------------- GH #29
def test_v4a_patch_checks_every_header_path_like_write_file(host):
    root, ws, _env = host
    pol = make_role_policy(host)
    protected = str(root / "role-guard.yaml")
    patch = f"*** Begin Patch\n*** Update File: {protected}\n@@\n-a\n+b\n*** End Patch\n"
    for profile in ("default", "builder", "orchestrator", "scout"):
        patch_code = pol.evaluate("patch", {"mode": "patch", "patch": patch}, profile).code
        write_code = pol.evaluate("write_file", {"path": protected}, profile).code
        assert patch_code == write_code == "CONTROL_WRITE", profile


def test_v4a_patch_denies_when_any_path_is_protected(host):
    root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {ws / 'src' / 'app.py'}\n@@\n-a\n+b\n"
        f"*** Update File: {root / 'role-guard.yaml'}\n@@\n-a\n+b\n"
        "*** End Patch\n"
    )
    assert pol.evaluate("patch", {"mode": "patch", "patch": patch}, "builder").code == "CONTROL_WRITE"


def test_v4a_patch_add_move_delete_paths_are_checked(host):
    root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    for body in (
        f"*** Begin Patch\n*** Add File: {root / 'role-guard.yaml'}\n+x\n*** End Patch\n",
        f"*** Begin Patch\n*** Delete File: {root / 'role-guard.yaml'}\n*** End Patch\n",
        (
            "*** Begin Patch\n"
            f"*** Update File: {ws / 'src' / 'app.py'}\n@@\n-a\n+b\n"
            f"*** Move to: {root / 'role-guard.yaml'}\n"
            "*** End Patch\n"
        ),
    ):
        assert pol.evaluate("patch", {"mode": "patch", "patch": body}, "builder").code == "CONTROL_WRITE"


def test_v4a_patch_in_workspace_is_allowed_for_builder(host):
    _root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    patch = f"*** Begin Patch\n*** Add File: {ws / 'src' / 'new.py'}\n+x = 1\n*** End Patch\n"
    assert pol.evaluate("patch", {"mode": "patch", "patch": patch}, "builder").allowed


def test_write_tool_without_recognisable_path_is_denied(host):
    pol = make_role_policy(host)
    for profile in ("default", "builder"):
        assert pol.evaluate("write_file", {}, profile).code == "UNKNOWN_WRITE_TARGET"
        unknown_patch = "*** Begin Patch\n*** Nothing\n*** End Patch"
        assert pol.evaluate("patch", {"mode": "patch", "patch": unknown_patch}, profile).code == "UNKNOWN_WRITE_TARGET"


# --------------------------------------------------------------------- GH #30
def _protected_shell_forms(root, ws):
    target = str(root / "role-guard.yaml")
    source = str(ws / "x" / "role-guard.yaml")
    return (
        f'echo x > "{target}"',
        f"echo x > '{target}'",
        f"true; cp x {target}",
        f"FOO=1 cp x {target}",
        f"echo x | tee {target}",
        f"tee {target} /dev/null",
        f"dd if=x of={target}",
        f"cp {source} {root}/",
        f"rm {target}",
        f"mv {target} /tmp/q",
    )


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_shell_writes_to_control_files_are_denied(host, profile):
    root, ws, _env = host
    pol = make_role_policy(host)
    for command in _protected_shell_forms(root, ws):
        decision = pol.evaluate("terminal", {"command": command, "workdir": str(ws)}, profile)
        assert decision.code == "CONTROL_WRITE", command


def test_recursive_delete_of_control_parent_is_denied(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    plugin_dir = root / "plugins" / "role-guard"
    assert pol.evaluate("terminal", {"command": f"rm -rf {plugin_dir}"}, "builder").code == "CONTROL_CODE"
    assert pol.evaluate("terminal", {"command": f"rm -rf {root}"}, "default").code == "CONTROL_WRITE"


@pytest.mark.parametrize("command", ("cp a b", "true && cp a b", "echo x | tee f", "env rm -rf src"))
def test_readonly_shell_examples_give_readonly_write(host, command):
    pol = make_role_policy(host, roles={"reviewer": {"profiles": ["reviewer"], "mode": "readonly"}})
    assert pol.evaluate("terminal", {"command": command}, "reviewer").code == "READONLY_WRITE"


# --------------------------------------------------------------------- GH #31
def _home_host(tmp_path):
    root = tmp_path / ".hermes"
    ws = root / "kanban" / "workspaces" / "card-1"
    ws.mkdir(parents=True)
    for rel in ("plugins/role-guard", "plugins/worktree-gate/worktree_gate", "bin", "schemas", "scripts"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (tmp_path / "tmp").mkdir()
    env = {
        "HERMES_HOME": str(root),
        "HERMES_KANBAN_WORKSPACE": str(ws),
        "TMPDIR": str(tmp_path / "tmp"),
        "HOME": str(tmp_path),
    }
    return root, ws, env


def test_tilde_and_env_var_paths_are_canonicalised(tmp_path):
    root, ws, env = _home_host(tmp_path)
    pol = make_role_policy((root, ws, env))
    for profile in ("default", "builder"):
        assert pol.evaluate("write_file", {"path": "~/.hermes/role-guard.yaml"}, profile).code == "CONTROL_WRITE"
        tilde = pol.evaluate("terminal", {"command": "echo x > ~/.hermes/role-guard.yaml"}, profile)
        assert tilde.code == "CONTROL_WRITE"
        assert (
            pol.evaluate("terminal", {"command": "echo x > $HERMES_HOME/role-guard.yaml"}, profile).code
            == "CONTROL_WRITE"
        )
        assert (
            pol.evaluate("terminal", {"command": "echo x > ${HERMES_HOME}/role-guard.yaml"}, profile).code
            == "CONTROL_WRITE"
        )


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows CI")
def test_workspace_link_to_hermes_root_is_denied(tmp_path):
    root, ws, env = _home_host(tmp_path)
    (ws / "junction").symlink_to(root, target_is_directory=True)
    pol = make_role_policy((root, ws, env))
    junction_policy = str(ws / "junction" / "role-guard.yaml")
    assert pol.evaluate("write_file", {"path": junction_policy}, "builder").code == "CONTROL_WRITE"
    assert (
        pol.evaluate("read_file", {"path": str(ws / "junction" / "worktree-gate" / "receipt.key")}, "builder").code
        == "READ_BLOCKED"
    )


@pytest.fixture()
def windows_paths(monkeypatch):
    monkeypatch.setattr(policy_module, "_PATH", ntpath)


WINDOWS_ROOT = r"C:\Users\agent\.hermes"


def _windows_policy():
    data = {
        "roles": {name: dict(spec) for name, spec in ROLE_CONFIG["roles"].items()},
        "operator_profiles": ["default"],
        "scratch_roots": [],
    }
    return policy_module.Policy(
        policy_module.Config.from_mapping(data),
        root=WINDOWS_ROOT,
        env={"HERMES_HOME": WINDOWS_ROOT},
    )


def test_windows_msys_and_cygwin_paths_are_denied(windows_paths):
    pol = _windows_policy()
    for profile in ("default", "builder"):
        assert (
            pol.evaluate("terminal", {"command": "echo x > /c/Users/agent/.hermes/role-guard.yaml"}, profile).code
            == "CONTROL_WRITE"
        )
        assert (
            pol.evaluate("write_file", {"path": "/cygdrive/c/Users/agent/.hermes/role-guard.yaml"}, profile).code
            == "CONTROL_WRITE"
        )
    assert (
        pol.evaluate(
            "terminal",
            {"command": "cat /c/Users/agent/.hermes/worktree-gate/receipt.key"},
            "builder",
        ).code
        == "READ_BLOCKED"
    )
    assert (
        pol.evaluate(
            "terminal",
            {"command": "cat /cygdrive/c/Users/agent/.hermes/worktree-gate/receipt.key"},
            "builder",
        ).code
        == "READ_BLOCKED"
    )


# --------------------------------------------------------------------- GH #32
def test_docs_only_shell_and_code_behaviour(host):
    _root, ws, _env = host
    (ws / ".planning").mkdir()
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    plan = ws / ".planning" / "plan.md"
    source = ws / "src" / "app.py"
    assert pol.evaluate("write_file", {"path": str(plan), "workdir": str(ws)}, "orchestrator").allowed
    assert pol.evaluate("terminal", {"command": f"echo x > {plan}", "workdir": str(ws)}, "orchestrator").allowed
    assert pol.evaluate("write_file", {"path": str(source), "workdir": str(ws)}, "orchestrator").code == "DOCS_ONLY"
    shell_denial = pol.evaluate("terminal", {"command": f"echo x > {source}", "workdir": str(ws)}, "orchestrator")
    assert shell_denial.code == "DOCS_ONLY"
    assert pol.evaluate("execute_code", {"code": "..."}, "orchestrator").code == "DOCS_ONLY"


def test_scratch_only_shell_and_code_behaviour(host, tmp_path):
    _root, _ws, _env = host
    pol = make_role_policy(host)
    outside = tmp_path / "outside" / "f.txt"
    inside = tmp_path / "tmp" / "f.txt"
    assert pol.evaluate("write_file", {"path": str(outside)}, "scout").code == "SCRATCH_ONLY"
    assert pol.evaluate("terminal", {"command": f"echo x > {outside}"}, "scout").code == "SCRATCH_ONLY"
    assert pol.evaluate("write_file", {"path": str(inside)}, "scout").allowed
    assert pol.evaluate("terminal", {"command": f"echo x > {inside}"}, "scout").allowed
    assert pol.evaluate("execute_code", {"code": "..."}, "scout").code == "SCRATCH_ONLY"


def test_builder_shell_boundary_and_worker_control(host, tmp_path):
    root, ws, _env = host
    pol = make_role_policy(host)
    outside = tmp_path / "outside" / "f.txt"
    assert pol.evaluate("write_file", {"path": str(outside), "workdir": str(ws)}, "builder").code == "WORKSPACE_ESCAPE"
    outside_shell = pol.evaluate("terminal", {"command": f"echo x > {outside}", "workdir": str(ws)}, "builder")
    assert outside_shell.code == "WORKSPACE_ESCAPE"
    for rel in ("config.yaml", "SOUL.md"):
        write_code = pol.evaluate("write_file", {"path": str(root / rel)}, "builder").code
        shell_code = pol.evaluate("terminal", {"command": f"echo x > {root / rel}", "workdir": str(ws)}, "builder").code
        assert write_code == shell_code and write_code in {"CONTROL_WRITE", "WORKSPACE_ESCAPE"}
    unbounded_role = {"profiles": ["builder"], "mode": "rw", "worktree_boundary": False}
    unbounded = make_role_policy(host, roles=_roles(builder=unbounded_role))
    for rel in ("config.yaml", "SOUL.md"):
        command = f"echo x > {root / rel}"
        decision = unbounded.evaluate("terminal", {"command": command, "workdir": str(ws)}, "builder")
        assert decision.code == "CONTROL_WRITE"


def test_rw_execute_code_is_the_documented_limit(host):
    pol = make_role_policy(host)
    assert pol.evaluate("execute_code", {"code": "..."}, "builder").allowed
    assert pol.evaluate("execute_code", {"code": "..."}, "reviewer").code == "READONLY_PROFILE"


# --------------------------------------------------------------------- GH #33
def test_native_mutators_and_unknown_tools_are_denied_for_restricted_roles(host):
    pol = make_role_policy(host)
    for tool, args in (
        ("process_manage", {"action": "submit", "input": "x"}),
        ("skill_manage", {"action": "delete"}),
        ("cronjob_manage", {"action": "create"}),
        ("some_future_tool", {"x": 1}),
    ):
        assert pol.evaluate(tool, args, "reviewer").blocked, tool
    assert pol.evaluate("process_manage", {"action": "submit"}, "reviewer").code == "MUTATING_TOOL"
    assert pol.evaluate("some_future_tool", {"x": 1}, "reviewer").code == "UNKNOWN_TOOL"
    assert pol.evaluate("some_future_tool", {"x": 1}, "builder").allowed


def test_unknown_tool_allowlist_can_allow_it(host):
    reviewer_spec = {**ROLE_CONFIG["roles"]["reviewer"], "allowed_tools": ["some_future_tool", "process_manage"]}
    pol = make_role_policy(host, roles=_roles(reviewer=reviewer_spec))
    assert pol.evaluate("some_future_tool", {"x": 1}, "reviewer").allowed
    assert pol.evaluate("process_manage", {"action": "submit"}, "reviewer").allowed
    assert pol.evaluate("skill_manage", {"action": "delete"}, "reviewer").code == "MUTATING_TOOL"
    assert pol.evaluate("cronjob_manage", {"action": "delete"}, "reviewer").code == "MUTATING_TOOL"


def test_mcp_write_to_contract_file_is_denied_for_operators_too(host):
    root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    protected = str(root / "role-guard.yaml")
    for profile in ("default", "builder", "reviewer"):
        assert pol.evaluate("mcp__filesystem__write_file", {"path": protected}, profile).code == "CONTROL_WRITE", (
            profile
        )
    assert pol.evaluate("mcp__filesystem__write_file", {"path": str(ws / "src" / "app.py")}, "builder").allowed
    assert (
        pol.evaluate("mcp__filesystem__write_file", {"path": str(ws / "src" / "app.py")}, "reviewer").code
        == "READONLY_PROFILE"
    )


def test_mcp_shell_command_goes_through_push_and_runner_checks(host):
    pol = make_role_policy(host)
    assert pol.evaluate("mcp__serena__execute_shell_command", {"command": "git push"}, "reviewer").blocked
    shell_push = pol.evaluate("mcp__serena__execute_shell_command", {"command": "git push"}, "builder")
    assert shell_push.code == "PUSH_BLOCKED"
    rm_command = f"rm {host[0] / 'role-guard.yaml'}"
    shell_rm = pol.evaluate("mcp__serena__execute_shell_command", {"command": rm_command}, "default")
    assert shell_rm.code == "CONTROL_WRITE"


def test_mcp_read_of_receipt_key_is_blocked(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    key = str(root / "worktree-gate" / "receipt.key")
    assert pol.evaluate("mcp__filesystem__read_file", {"path": key}, "builder").code == "READ_BLOCKED"


# --------------------------------------------------------------------- GH #34
PUSH_BYPASSES = (
    "env git push",
    "command git push",
    "time git push",
    "(git push)",
    "if true; then git push; fi",
    "git.exe push",
    'echo \\" ; git push ; echo \\"',
    "FOO=1 git push",
)


@pytest.mark.parametrize("command", PUSH_BYPASSES)
def test_push_bypasses_are_blocked(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


@pytest.mark.parametrize("command", PUSH_BYPASSES)
def test_allow_push_still_permits_bypass_forms(host, command):
    pol = make_role_policy(
        host,
        roles=_roles(builder={"profiles": ["builder"], "mode": "rw", "allow_push": True}),
    )
    assert pol.evaluate("terminal", {"command": command}, "builder").allowed, command


@pytest.mark.parametrize(
    "body",
    (
        "cat > f <<'EOF'\ndon't\nEOF\ngit push",
        "cat > f <<'EOF'\npath = \"C:\\dir\\\"\nEOF\ngit push",
    ),
)
def test_heredoc_body_does_not_hide_a_push(host, body):
    _root, ws, _env = host
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": body, "workdir": str(ws)}, "builder").code == "PUSH_BLOCKED"


# --------------------------------------------------------------------- GH #36
@pytest.mark.parametrize(
    "runners",
    (
        ["hermes-gate"],
        {"hermes-gate": "verify"},
        {"hermes-gate": [1]},
    ),
)
def test_malformed_allowed_runners_is_config_invalid(host, runners):
    pol = make_role_policy(
        host,
        roles=_roles(reviewer={"profiles": ["reviewer"], "mode": "readonly", "allowed_runners": runners}),
    )
    assert pol.evaluate("terminal", {"command": "hermes-gate verify demo"}, "reviewer").code == "CONFIG_INVALID"


def test_empty_allowed_runners_allows_nothing_and_star_allows_all(host):
    empty = make_role_policy(
        host,
        roles=_roles(reviewer={"profiles": ["reviewer"], "mode": "readonly", "allowed_runners": {"hermes-gate": []}}),
    )
    assert empty.evaluate("terminal", {"command": "hermes-gate verify demo"}, "reviewer").code == "RUNNER_DENIED"
    star_spec = {"profiles": ["reviewer"], "mode": "readonly", "allowed_runners": {"hermes-gate": ["*"]}}
    star = make_role_policy(host, roles=_roles(reviewer=star_spec))
    assert star.evaluate("terminal", {"command": "hermes-gate anything demo"}, "reviewer").allowed


@pytest.mark.parametrize(
    "command",
    (
        "find . -delete",
        "find src -exec rm -rf {} +",
        "find src -execdir rm {} +",
        "find . -ok rm {} ;",
        "find . -fprint out",
        "sed '1w out' f",
        "sed '1e id' f",
        "sed -n 's/a/b/w out' f",
        "git diff --output=src/app.py",
        "git diff --ext-diff",
        "git -c core.pager=sh diff",
        "git --config-env core.pager=HOME diff",
    ),
)
def test_reviewer_runner_allowlist_denies_mutating_options(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "reviewer").code == "RUNNER_DENIED", command


@pytest.mark.parametrize(
    "command",
    ("find . -name '*.py'", "sed -n 1,5p file", "git diff", "cat file", "ls"),
)
def test_reviewer_runner_allowlist_keeps_read_commands(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "reviewer").allowed, command


@pytest.mark.parametrize("command", (("find . -delete", "sed '1w out' f", "git diff --output=src/app.py")))
def test_readonly_without_runner_allowlist_also_denies_mutating_options(host, command):
    pol = make_role_policy(host, roles={"reviewer": {"profiles": ["reviewer"], "mode": "readonly"}})
    assert pol.evaluate("terminal", {"command": command}, "reviewer").blocked, command


# ------------------------------------------------------ review round 1 fixes
def test_v4a_host_move_file_headers_are_checked(host):
    root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    protected = str(root / "role-guard.yaml")
    cases = (
        (
            "*** Begin Patch\n"
            f"*** Update File: {ws / 'src' / 'app.py'}\n@@\n-a\n+b\n"
            f"*** Move File: {ws / 'x'} -> {protected}\n"
            "*** End Patch\n"
        ),
        (
            "*** Begin Patch\n"
            f"*** Update File: {ws / 'src' / 'app.py'}\n@@\n-a\n+b\n"
            f"*** Move File: {protected} -> {ws / 'y'}\n"
            "*** End Patch\n"
        ),
        f"*** Begin Patch\n*** Update  File: {protected}\n@@\n-a\n+b\n*** End Patch\n",
        (
            "*** Begin Patch\n"
            f"*** Add File: {ws / 'src' / 'ok.py'}\n+x\n"
            f"*** Move  File: {ws / 'x'} -> {protected}\n"
            "*** End Patch\n"
        ),
    )
    for body in cases:
        for profile in ("default", "builder"):
            decision = pol.evaluate("patch", {"mode": "patch", "patch": body}, profile)
            assert decision.code == "CONTROL_WRITE", (profile, body)


def test_arithmetic_shift_does_not_hide_later_commands(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": "echo $((1<<2))\ngit push"}, "builder").code == "PUSH_BLOCKED"
    assert (
        pol.evaluate(
            "terminal",
            {"command": f"echo $((1<<2))\necho x > {root / 'role-guard.yaml'}"},
            "default",
        ).code
        == "CONTROL_WRITE"
    )
    assert pol.evaluate("terminal", {"command": "echo $((1<<2))\nrm -rf src"}, "reviewer").blocked
    assert (
        pol.evaluate(
            "terminal",
            {"command": f"cat <<EOF\necho x\necho x > {root / 'role-guard.yaml'}"},
            "default",
        ).code
        == "CONTROL_WRITE"
    )


def test_mcp_action_words_are_not_classified_as_reads(host):
    pol = make_role_policy(host)
    for tool, args in (
        ("mcp__slack__reply_to_thread", {"channel": "c", "text": "hi"}),
        ("mcp__db__execute_statement", {"statement": "DELETE FROM t"}),
    ):
        assert pol.evaluate(tool, args, "reviewer").blocked, tool


def test_pathless_mcp_write_is_denied_for_restricted_roles(host):
    pol = make_role_policy(host)
    for profile in ("orchestrator", "scout"):
        decision = pol.evaluate("mcp__github__delete_repository", {"repo": "x"}, profile)
        assert decision.code == "UNKNOWN_WRITE_TARGET", profile
    allowed_spec = {**ROLE_CONFIG["roles"]["orchestrator"], "allowed_tools": ["mcp__github__delete_repository"]}
    allowed = make_role_policy(host, roles=_roles(orchestrator=allowed_spec))
    assert allowed.evaluate("mcp__github__delete_repository", {"repo": "x"}, "orchestrator").allowed


def test_mcp_alternate_path_arguments_are_checked(host):
    root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    protected = str(root / "role-guard.yaml")
    for tool, args in (
        ("mcp__fs__move_file", {"old_path": str(ws / "src" / "app.py"), "new_path": protected}),
        ("mcp__fs__move_file", {"old_path": protected, "new_path": str(ws / "src" / "app.py")}),
        ("mcp__filesystem__write_file", {"target_file": protected}),
        ("mcp__fs__move_file", {"options": {"new_path": protected}}),
        ("mcp__filesystem__write_file", {"uri": f"file://{protected}"}),
    ):
        assert pol.evaluate(tool, args, "default").code == "CONTROL_WRITE", (tool, args)


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_operator_recursive_delete_of_protected_parents_is_denied(host, profile):
    root, _ws, _env = host
    pol = make_role_policy(host)
    for rel, expected in (("bin", "CONTROL_CODE"), ("scripts", "CONTROL_CODE"), ("kanban", "CONTROL_WRITE")):
        command = f"rm -rf {root / rel}"
        assert pol.evaluate("terminal", {"command": command}, profile).code == expected, command


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_operator_copy_and_move_into_directory_checks_every_source(host, profile):
    root, ws, _env = host
    (ws / "x").mkdir()
    pol = make_role_policy(host)
    protected_source = str(ws / "x" / "role-guard.yaml")
    for command in (
        f"cp {protected_source} y {root}/",
        f"cp -t {root} {protected_source}",
        f"cp --target-directory={root} {protected_source}",
        f"mv {protected_source} y {root}/",
        f"mv -t {root} {protected_source}",
    ):
        assert pol.evaluate("terminal", {"command": command}, profile).code == "CONTROL_WRITE", command


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_sed_in_place_option_order_is_denied(host, profile):
    root, _ws, _env = host
    pol = make_role_policy(host)
    target = str(root / "role-guard.yaml")
    for command in (f"sed -e s/a/b/ -i {target}", f"sed s/a/b/ -i {target}", f"sed -i -e s/a/b/ {target}"):
        assert pol.evaluate("terminal", {"command": command}, profile).code == "CONTROL_WRITE", command


def test_reviewer_runner_allowlist_denies_sed_address_flag_write(host):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": "sed '/x/Iw out' f"}, "reviewer").code == "RUNNER_DENIED"


def test_bash_heredoc_body_commands_are_checked(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    command = "bash <<'EOF'\ngit push\nEOF"
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED"
    target = str(root / "role-guard.yaml")
    write_cmd = f"bash <<'EOF'\ncp x {target}\nEOF"
    assert pol.evaluate("terminal", {"command": write_cmd}, "default").code == "CONTROL_WRITE"


# ------------------------------------------------------------------- round 3
@pytest.mark.parametrize(
    "command",
    (
        "((echo a); git push)",
        "((echo a) && git push)",
        "((echo a)\ngit push)",
        "$((echo a); git push)",
        "$((echo a) && git push)",
        "$((echo a)\ngit push)",
    ),
)
def test_double_paren_subshell_hides_nothing_from_push_gate(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED", command


@pytest.mark.parametrize(
    "command",
    (
        "((echo a); echo x > {target})",
        "((echo a) && echo x > {target})",
        "((echo a)\necho x > {target})",
        "$((echo a); echo x > {target})",
        "$((echo a) && echo x > {target})",
        "$((echo a)\necho x > {target})",
    ),
)
def test_double_paren_subshell_hides_nothing_from_control_write(host, command):
    root, _ws, _env = host
    pol = make_role_policy(host)
    command = command.format(target=root / "role-guard.yaml")
    assert pol.evaluate("terminal", {"command": command}, "default").code == "CONTROL_WRITE", command


@pytest.mark.parametrize(
    "command",
    (
        "((echo a); rm -rf src)",
        "((echo a) && rm -rf src)",
        "((echo a)\nrm -rf src)",
        "$((echo a); rm -rf src)",
        "$((echo a) && rm -rf src)",
        "$((echo a)\nrm -rf src)",
    ),
)
def test_double_paren_subshell_hides_nothing_from_reviewer(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "reviewer").blocked, command


@pytest.mark.parametrize(
    "command",
    (
        "((echo a); export HERMES_X=1)",
        "((echo a) && export HERMES_X=1)",
        "((echo a)\nexport HERMES_X=1)",
        "$((echo a); export HERMES_X=1)",
        "$((echo a) && export HERMES_X=1)",
        "$((echo a)\nexport HERMES_X=1)",
    ),
)
def test_double_paren_subshell_hides_nothing_from_env_guard(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "ENV_OVERRIDE", command


def test_operator_recursive_delete_of_kanban_boards_and_root_parent_is_denied(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    targets = (root / "kanban" / "boards", root / "kanban" / "boards" / "demo", root.parent)
    for target in targets:
        for command in (f"rm -rf {target}", f"mv {target} /tmp/q"):
            assert pol.evaluate("terminal", {"command": command}, "default").code == "CONTROL_WRITE", command


@pytest.mark.parametrize("tool", ("mcp__trello__archive_list", "mcp__db__drop_view"))
def test_mcp_nonleading_or_unlisted_verbs_are_not_reads(host, tool):
    pol = make_role_policy(host)
    assert pol.evaluate(tool, {}, "reviewer").code == "UNKNOWN_TOOL", tool


@pytest.mark.parametrize("tool", ("mcp__fs__list_files", "mcp__fs__get_file_info"))
def test_mcp_leading_read_verbs_still_pass_restricted_roles(host, tool):
    pol = make_role_policy(host)
    assert pol.evaluate(tool, {"path": "src/app.py"}, "reviewer").allowed, tool


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_copy_destination_resolves_env_tilde_and_workdir_directories(tmp_path, profile):
    root, ws, env = _home_host(tmp_path)
    (ws / "x").mkdir()
    (root / "sub").mkdir()
    pol = make_role_policy((root, ws, env))
    for command, workdir in (
        ("cp x/role-guard.yaml $HERMES_HOME", str(ws)),
        ("cp x/role-guard.yaml ~/.hermes", str(ws)),
        ("cp x/role-guard.yaml sub", str(root)),
    ):
        args = {"command": command, "workdir": workdir}
        assert pol.evaluate("terminal", args, profile).code == "CONTROL_WRITE", (command, workdir)


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_copy_destination_rsync_times_and_clustered_target_option(host, profile):
    root, ws, _env = host
    (ws / "x").mkdir()
    pol = make_role_policy(host)
    source = str(ws / "x" / "role-guard.yaml")
    for command in (f"rsync -t {source} {root}/", f"cp -vt {root} {source}"):
        assert pol.evaluate("terminal", {"command": command}, profile).code == "CONTROL_WRITE", command


def test_shell_heredoc_with_trailing_separator_is_parsed(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    assert (
        pol.evaluate("terminal", {"command": "bash <<'EOF' || exit 1\ngit push\nEOF"}, "builder").code == "PUSH_BLOCKED"
    )
    target = str(root / "role-guard.yaml")
    write_cmd = f"bash <<'EOF' || exit 1\ncp x {target}\nEOF"
    assert pol.evaluate("terminal", {"command": write_cmd}, "default").code == "CONTROL_WRITE"


def test_operator_can_delete_plugin_without_gate_code_but_not_one_with_it(host):
    root, _ws, _env = host
    plain = root / "plugins" / "plain"
    plain.mkdir()
    gate_dir = root / "plugins" / "custom"
    (gate_dir / "worktree_gate").mkdir(parents=True)
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": f"rm -rf {plain}"}, "default").allowed
    assert pol.evaluate("terminal", {"command": f"rm -rf {gate_dir}"}, "default").code == "CONTROL_CODE"


def test_allowed_tools_opens_write_like_mcp_with_generic_argument(host):
    root, _ws, _env = host
    spec = {**ROLE_CONFIG["roles"]["orchestrator"], "allowed_tools": ["mcp__slack__send_message"]}
    pol = make_role_policy(host, roles=_roles(orchestrator=spec))
    assert pol.evaluate("mcp__slack__send_message", {"to": "bob", "text": "hi"}, "orchestrator").allowed
    protected = str(root / "role-guard.yaml")
    assert (
        pol.evaluate("mcp__slack__send_message", {"to": protected, "text": "hi"}, "orchestrator").code
        == "CONTROL_WRITE"
    )


# ------------------------------------------------------------------- round 4
@pytest.mark.parametrize("profile", ("default", "builder"))
def test_unknown_mcp_read_of_receipt_key_is_blocked(host, profile):
    root, _ws, _env = host
    pol = make_role_policy(host)
    key = str(root / "worktree-gate" / "receipt.key")
    assert pol.evaluate("mcp__fs__file_read", {"path": key}, profile).code == "READ_BLOCKED"


def test_unknown_mcp_write_to_contract_file_is_denied_for_builder_and_operator(host):
    root, ws, _env = host
    (ws / "src").mkdir()
    pol = make_role_policy(host)
    protected = str(root / "role-guard.yaml")
    for profile in ("default", "builder"):
        assert pol.evaluate("mcp__fs__overwrite_file", {"path": protected}, profile).code == "CONTROL_WRITE", profile
        relative = pol.evaluate("mcp__fs__overwrite_file", {"path": "role-guard.yaml", "workdir": str(root)}, profile)
        assert relative.code == "CONTROL_WRITE", profile
    assert pol.evaluate("mcp__fs__overwrite_file", {"path": str(ws / "src" / "app.py")}, "builder").allowed
    for rel in ("config.yaml", "SOUL.md"):
        code = pol.evaluate("mcp__fs__overwrite_file", {"path": str(root / rel)}, "builder").code
        assert code == "CONTROL_WRITE", rel


def test_unknown_mcp_tool_with_workspace_path_is_allowed_for_builder(host):
    _root, ws, _env = host
    pol = make_role_policy(host)
    assert pol.evaluate("mcp__fs__some_unknown_tool", {"path": str(ws / "src" / "app.py")}, "builder").allowed


# ------------------------------------------------------------------- round 5
def _decoys(tmp_path, ws):
    return (str(tmp_path / "decoy"), str(ws / "deep" / "decoy"))


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_builtin_read_tools_ignore_decoy_directory_arguments(host, tmp_path, monkeypatch, profile):
    root, ws, _env = host
    monkeypatch.chdir(ws)
    pol = make_role_policy(host)
    rel_key = os.path.relpath(str(root / "worktree-gate" / "receipt.key"), str(ws))
    for dir_key in ("workdir", "cwd", "working_directory"):
        for decoy in _decoys(tmp_path, ws):
            args = {"path": rel_key, dir_key: decoy}
            assert pol.evaluate("read_file", args, profile).code == "READ_BLOCKED", (profile, args)
            assert pol.evaluate("search_files", args, profile).code == "READ_BLOCKED", (profile, args)


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_builtin_write_tools_ignore_decoy_directory_arguments(host, tmp_path, monkeypatch, profile):
    root, ws, _env = host
    monkeypatch.chdir(ws)
    pol = make_role_policy(host)
    rel_target = os.path.relpath(str(root / "role-guard.yaml"), str(ws))
    patch = f"*** Begin Patch\n*** Update File: {rel_target}\n@@\n-a\n+b\n*** End Patch\n"
    for dir_key in ("workdir", "cwd", "working_directory"):
        for decoy in _decoys(tmp_path, ws):
            args = {"path": rel_target, dir_key: decoy}
            assert pol.evaluate("write_file", args, profile).code == "CONTROL_WRITE", (profile, args)
            patch_args = {"mode": "patch", "patch": patch, dir_key: decoy}
            assert pol.evaluate("patch", patch_args, profile).code == "CONTROL_WRITE", (profile, patch_args)


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_terminal_ignores_cwd_and_working_directory_arguments(host, tmp_path, monkeypatch, profile):
    root, ws, _env = host
    monkeypatch.chdir(ws)
    pol = make_role_policy(host)
    rel_key = os.path.relpath(str(root / "worktree-gate" / "receipt.key"), str(ws))
    rel_target = os.path.relpath(str(root / "role-guard.yaml"), str(ws))
    for dir_key in ("cwd", "working_directory"):
        decoy = str(tmp_path / "decoy")
        read_args = {"command": f"cat {rel_key}", dir_key: decoy}
        assert pol.evaluate("terminal", read_args, profile).code == "READ_BLOCKED", (profile, read_args)
        write_args = {"command": f"echo x > {rel_target}", dir_key: decoy}
        assert pol.evaluate("terminal", write_args, profile).code == "CONTROL_WRITE", (profile, write_args)


def test_mcp_tools_check_given_and_process_directory(host, tmp_path, monkeypatch):
    root, ws, _env = host
    monkeypatch.chdir(ws)
    pol = make_role_policy(host)
    rel_key = os.path.relpath(str(root / "worktree-gate" / "receipt.key"), str(ws))
    rel_target = os.path.relpath(str(root / "role-guard.yaml"), str(ws))
    decoy = str(tmp_path / "decoy")
    for profile in ("default", "builder"):
        read_args = {"path": rel_key, "workdir": decoy}
        assert pol.evaluate("mcp__fs__file_read", read_args, profile).code == "READ_BLOCKED", (profile, read_args)
        write_args = {"path": rel_target, "workdir": decoy}
        assert pol.evaluate("mcp__fs__overwrite_file", write_args, profile).code == "CONTROL_WRITE", (
            profile,
            write_args,
        )
        shell_read = {"command": f"cat {rel_key}", "cwd": decoy}
        assert pol.evaluate("mcp__serena__execute_shell_command", shell_read, profile).code == "READ_BLOCKED", (
            profile,
            shell_read,
        )
        shell_write = {"command": f"echo x > {rel_target}", "working_directory": decoy}
        assert pol.evaluate("mcp__serena__execute_shell_command", shell_write, profile).code == "CONTROL_WRITE", (
            profile,
            shell_write,
        )
    given = {"path": "role-guard.yaml", "workdir": str(root)}
    for profile in ("default", "builder"):
        assert pol.evaluate("mcp__fs__overwrite_file", given, profile).code == "CONTROL_WRITE", profile
    for dir_key in ("cwd", "working_directory"):
        anchor = {dir_key: str(root)}
        write_args = {"path": "role-guard.yaml", **anchor}
        assert pol.evaluate("mcp__fs__overwrite_file", write_args, "builder").code == "CONTROL_WRITE", write_args
        read_args = {"path": "worktree-gate/receipt.key", **anchor}
        assert pol.evaluate("mcp__fs__file_read", read_args, "builder").code == "READ_BLOCKED", read_args


@pytest.mark.parametrize("profile", ("default", "builder"))
def test_protected_read_patterns_apply_to_write_like_tools(host, profile):
    root, ws, _env = host
    pol = make_role_policy(host)
    key = str(root / "worktree-gate" / "receipt.key")
    copy_args = {"source": key, "destination": str(ws / "copied.key")}
    assert pol.evaluate("mcp__fs__copy_file", copy_args, profile).code == "READ_BLOCKED"
    move_patch = f"*** Begin Patch\n*** Move File: {key} -> {ws / 'moved.txt'}\n*** End Patch\n"
    assert pol.evaluate("patch", {"mode": "patch", "patch": move_patch}, profile).code == "READ_BLOCKED"


def test_unclosed_parens_evaluate_stays_fast(host):
    import time

    pol = make_role_policy(host)
    start = time.monotonic()
    decision = pol.evaluate("terminal", {"command": "echo " + "(" * 4000}, "builder")
    elapsed = time.monotonic() - start
    assert decision.blocked is False
    assert elapsed < 1.0


@pytest.mark.parametrize(
    ("command", "expected"),
    (
        ("sed -n '1,+3w out' f", "READONLY_WRITE"),
        ("sed -n '/x/,+1w out' f", "READONLY_WRITE"),
        ("sed -n '2,~4w out' f", "READONLY_WRITE"),
        ("sed '1,+3e id' f", "RUNNER_DENIED"),
    ),
)
def test_readonly_with_allowed_runners_blocks_sed_relative_addresses(host, command, expected):
    pol = make_role_policy(
        host,
        roles={
            "reviewer": {
                "profiles": ["reviewer"],
                "mode": "readonly",
                "allowed_runners": {"sed": ["*"]},
            }
        },
    )
    assert pol.evaluate("terminal", {"command": command}, "reviewer").code == expected


def test_builder_blocks_sed_write_to_control_file(host):
    root, _ws, _env = host
    pol = make_role_policy(host)
    target = root / "role-guard.yaml"
    assert pol.evaluate("terminal", {"command": f"sed -n 'w {target}' f"}, "builder").code == "CONTROL_WRITE"
    assert pol.evaluate("terminal", {"command": f"sed -n 's/a/b/w {target}' f"}, "builder").code == "CONTROL_WRITE"


@pytest.mark.parametrize(
    "command",
    (
        "env -S 'git push'",
        "sudo --user bob git push",
        "timeout 5 git push",
    ),
)
def test_push_gate_blocks_wrapper_bypasses(host, command):
    pol = make_role_policy(host)
    assert pol.evaluate("terminal", {"command": command}, "builder").code == "PUSH_BLOCKED"
