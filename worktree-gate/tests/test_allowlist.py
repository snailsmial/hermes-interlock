"""Contract tests for ``hermes gate allowlist`` (read-only config diff)."""

from __future__ import annotations

import argparse
import textwrap
from pathlib import Path

import pytest
from worktree_gate import cli
from worktree_gate.errors import ContractError

REVIEWER_YAML = """\
roles:
  reviewer:
    profiles: [reviewer]
    mode: readonly
    allowed_runners:
      hermes-gate: [verify, collect, review-run]
      worktree_gate: [collect, review-run, verify]
operator_profiles: [default]
"""


def _home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str | None = REVIEWER_YAML) -> Path:
    home = tmp_path / "hermes"
    home.mkdir()
    if text is not None:
        (home / "role-guard.yaml").write_text(textwrap.dedent(text), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    return home


def test_allowlist_print_outputs_sorted_yaml_for_runner(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path, None)
    assert cli.main(["allowlist", "--print"]) == 0
    assert capsys.readouterr().out == "hermes-gate: [collect, review-run, verify]\n"

    assert cli.main(["allowlist", "--print", "--runner", "worktree_gate"]) == 0
    assert capsys.readouterr().out == "worktree_gate: [collect, review-run, verify]\n"


def test_allowlist_print_rejects_unsafe_runner_name(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path, None)
    assert cli.main(["allowlist", "--print", "--runner", "bad\nkey"]) == 2
    assert "CONFIG_INVALID" in capsys.readouterr().err


def test_allowlist_check_match_returns_zero(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path)
    assert cli.main(["allowlist", "--check"]) == 0
    out = capsys.readouterr().out
    assert "reviewer" in out
    assert "hermes-gate" in out
    assert "match" in out


def test_allowlist_check_uses_runner_flag(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path)
    assert cli.main(["allowlist", "--check", "--runner", "worktree_gate"]) == 0
    assert "match" in capsys.readouterr().out


def test_allowlist_check_missing_entry_is_drift(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, collect]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 1
    out = capsys.readouterr().out
    assert "drift" in out
    assert "missing: review-run" in out


def test_allowlist_check_extra_entry_is_drift(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, collect, review-run, reclaim]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 1
    out = capsys.readouterr().out
    assert "drift" in out
    assert "extra: reclaim" in out


def test_allowlist_check_reports_missing_and_extra_together(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, reclaim]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 1
    out = capsys.readouterr().out
    assert "missing: collect, review-run" in out
    assert "extra: reclaim" in out


def test_allowlist_check_wildcard_is_drift(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: ["*"]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 1
    out = capsys.readouterr().out
    assert "drift" in out
    assert "extra: *" in out
    assert "wildcard" in out


def test_allowlist_check_role_without_allowlist_is_drift(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 1
    out = capsys.readouterr().out
    assert "missing: collect, review-run, verify" in out


def test_allowlist_check_runner_not_listed_is_drift(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path)
    assert cli.main(["allowlist", "--check", "--runner", "hermes"]) == 1
    out = capsys.readouterr().out
    assert "missing: collect, review-run, verify" in out


def test_allowlist_check_resolves_role_that_owns_profile(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          personas:
            profiles: [checker]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, collect, review-run]
        """,
    )
    assert cli.main(["allowlist", "--check", "--profile", "checker"]) == 0
    out = capsys.readouterr().out
    assert "personas" in out
    assert "checker" in out
    assert "match" in out


def test_allowlist_check_unmapped_profile_returns_two(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [checker]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, collect, review-run]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 2
    assert "UNMAPPED_PROFILE" in capsys.readouterr().err


def test_allowlist_check_operator_profile_has_no_role(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path)
    assert cli.main(["allowlist", "--check", "--profile", "default"]) == 2
    assert "UNMAPPED_PROFILE" in capsys.readouterr().err


def test_allowlist_check_missing_config_returns_two(monkeypatch, tmp_path, capsys):
    _home(monkeypatch, tmp_path, None)
    assert cli.main(["allowlist", "--check"]) == 2
    assert "CONFIG_INVALID" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        "roles: [\n",
        "- just\n- a list\n",
        "roles: []\n",
        "roles: {}\n",
        "roles:\n  reviewer:\n    mode: readonly\n",
        "roles:\n  reviewer:\n    profiles: reviewer\n    mode: readonly\n",
        "roles:\n  reviewer:\n    profiles: [reviewer]\n    mode: readonly\n    allowed_runners: [verify]\n",
        (
            "roles:\n  reviewer:\n    profiles: [reviewer]\n    mode: readonly\n"
            "    allowed_runners:\n      hermes-gate: verify\n"
        ),
        (
            "roles:\n  reviewer:\n    profiles: [reviewer]\n    mode: readonly\n"
            "    allowed_runners:\n      hermes-gate: [verify, 7]\n"
        ),
        (
            "roles:\n  reviewer:\n    profiles: [reviewer]\n    mode: readonly\n"
            "    allowed_runners:\n      hermes-gate: [verify, approve-merge]\n"
        ),
    ],
)
def test_allowlist_check_invalid_or_unsafe_config_returns_two(monkeypatch, tmp_path, capsys, text):
    _home(monkeypatch, tmp_path, text)
    assert cli.main(["allowlist", "--check"]) == 2
    err = capsys.readouterr().err
    assert any(code in err for code in ("CONFIG_INVALID", "ALLOWLIST_OPERATOR_ONLY"))


def test_allowlist_check_operator_only_command_names_entry(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, collect, review-run]
              hermes: [approve-merge]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 2
    err = capsys.readouterr().err
    assert "ALLOWLIST_OPERATOR_ONLY" in err
    assert "approve-merge" in err


def test_allowlist_check_honours_configured_operator_only_commands(monkeypatch, tmp_path, capsys):
    _home(
        monkeypatch,
        tmp_path,
        """\
        operator_only_commands: [reclaim]
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify, collect, review-run, reclaim]
        """,
    )
    assert cli.main(["allowlist", "--check"]) == 2
    err = capsys.readouterr().err
    assert "ALLOWLIST_OPERATOR_ONLY" in err
    assert "reclaim" in err


def test_allowlist_never_writes_the_role_config(monkeypatch, tmp_path):
    home = _home(
        monkeypatch,
        tmp_path,
        """\
        roles:
          reviewer:
            profiles: [reviewer]
            mode: readonly
            allowed_runners:
              hermes-gate: [verify]
        """,
    )
    path = home / "role-guard.yaml"
    before = path.read_bytes()
    assert cli.main(["allowlist", "--check"]) == 1
    assert cli.main(["allowlist", "--print"]) == 0
    assert path.read_bytes() == before
    assert sorted(item.name for item in home.iterdir()) == ["role-guard.yaml"]


def test_dispatch_without_handler_fails_closed():
    with pytest.raises(ContractError) as exc:
        cli.dispatch(argparse.Namespace())
    assert exc.value.code == "USAGE"


def test_gate_without_subcommand_exits_two(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_cli_has_no_not_implemented_path():
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert "NOT_IMPLEMENTED" not in source
    assert "_not_implemented" not in source
