"""``pre_verify`` receipt gate: one advisory directive per turn, shadow by default."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from worktree_gate import evidence, manifest, preverify

HEAD = "a" * 40
PAYLOAD_KEYS = (
    "session_id",
    "platform",
    "model",
    "coding",
    "attempt",
    "final_response",
    "changed_paths",
)


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


class FakeCtx:
    """The host surface the hook is registered through."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.hooks: list[tuple[str, Any]] = []
        self.commands: list[tuple[str, Any, Any]] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    def register_hook(self, name: str, callback: Any) -> None:
        self.hooks.append((name, callback))

    def register_cli_command(
        self, name: str, _help: str, setup_fn: Any, handler_fn: Any = None, **_kwargs: Any
    ) -> None:
        self.commands.append((name, setup_fn, handler_fn))

    def hook(self) -> Any:
        assert [name for name, _ in self.hooks] == ["pre_verify"], self.hooks
        return self.hooks[0][1]


def board_dir(home: Path, slug: str = "demo") -> Path:
    return home / "kanban" / "boards" / slug


def task_db(directory: Path, *, rows: list[tuple[str, str, str, str]] | None = None) -> Path:
    """A throwaway board database stand-in: only the ``tasks`` columns the gate reads."""
    directory.mkdir(parents=True, exist_ok=True)
    db = directory / "kanban.db"
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE IF EXISTS tasks")
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, workspace_path TEXT, branch_name TEXT, status TEXT)")
        conn.executemany(
            "INSERT INTO tasks VALUES (?, ?, ?, ?)",
            [("t1", "", "wt/t1", "running")] if rows is None else rows,
        )
        conn.commit()
    return db


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A board, a repo, a state dir with a receipt key, and a task row."""
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
    git(repo, "config", "user.email", "gate@example.invalid")
    git(repo, "config", "user.name", "Gate Test")
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "mod.py")
    git(repo, "commit", "-m", "init")

    directory = board_dir(home)
    directory.mkdir(parents=True)
    (directory / "orchestration.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "board_slug": "demo",
                "repo_root": str(repo),
                "base_ref": "refs/heads/main",
                "presets": {"lint": {"command": "true"}, "unit": {"command": "true"}},
            }
        ),
        encoding="utf-8",
    )
    db = task_db(directory, rows=[("t1", str(repo), "wt/t1", "running")])

    for name, value in {
        "HERMES_HOME": str(home),
        "HERMES_GATE_STATE_DIR": str(state),
        "HERMES_KANBAN_BOARD": "demo",
        "HERMES_KANBAN_TASK": "t1",
        "HERMES_KANBAN_WORKSPACE": str(repo),
    }.items():
        monkeypatch.setenv(name, value)
    for name in (
        "HERMES_EVIDENCE_DIR",
        "HERMES_GATE_EVIDENCE_KEY_FILE",
        "HERMES_REVIEW_EVIDENCE_KEY_FILE",
        "HERMES_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)

    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    return {
        "home": home,
        "state": state,
        "repo": repo,
        "board_dir": directory,
        "db": db,
        "key": key,
        "commit": head(repo),
        "shadow": state / preverify.SHADOW_LOG_NAME,
    }


def publish(
    workspace: dict[str, Any],
    *,
    preset: str = "lint",
    commit: str | None = None,
    board: str = "demo",
    task: str = "t1",
    exit_code: int = 0,
    tamper: bool = False,
    foreign_key: bool = False,
    timed_out: bool = False,
    ended: float = 2.0,
    manifest_digest: str | None = None,
) -> Path:
    key = workspace["key"]
    signer = b"z" * 32 if foreign_key else key
    receipt = evidence.build_receipt(
        key=signer,
        board=board,
        task=task,
        preset=preset,
        checks=(preset,),
        commit=commit or workspace["commit"],
        tree=git(workspace["repo"], "rev-parse", f"{commit or workspace['commit']}^{{tree}}").stdout.strip(),
        manifest_digest=manifest_digest or manifest.load_manifest(workspace["board_dir"] / "orchestration.json").digest,
        exit_code=exit_code,
        timed_out=timed_out,
        started=1.0,
        ended=ended,
        runner="builder",
    )
    signature = evidence.sign(signer, receipt)
    if tamper:
        receipt["result"]["exitCode"] = 1 if exit_code == 0 else 0
    return evidence.write_receipt(workspace["state"] / "receipts", receipt, signature)


def payload(**overrides: Any) -> dict[str, Any]:
    body = {
        "session_id": "s-1",
        "platform": "kanban",
        "model": "test-model",
        "coding": True,
        "attempt": 0,
        "final_response": "done",
        "changed_paths": ["mod.py"],
    }
    body.update(overrides)
    return body


def shadow_lines(workspace: dict[str, Any]) -> list[dict[str, Any]]:
    path = workspace["shadow"]
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def enforce(ctx_config: dict[str, Any] | None = None) -> Any:
    ctx = FakeCtx(ctx_config)
    preverify.register_hook(ctx)
    return ctx.hook()


def test_signature_reads_only_the_documented_payload_keys():
    import inspect

    signature = inspect.signature(preverify.on_pre_verify)
    documented = {name for name, param in signature.parameters.items() if param.kind is inspect.Parameter.KEYWORD_ONLY}
    assert documented == set(PAYLOAD_KEYS)
    assert tuple(preverify.PAYLOAD_KEYS) == PAYLOAD_KEYS


def test_complete_and_current_receipts_stay_silent(workspace):
    publish(workspace, preset="lint")
    publish(workspace, preset="unit")
    hook = enforce({"enforce": True})

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-present"
    assert line["would"] is None
    assert line["missing"] == [] and line["stale"] == []


def test_missing_preset_is_named_in_the_continue_message(workspace):
    publish(workspace, preset="lint")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    assert decision["action"] == "continue"
    message = decision["message"]
    assert "unit" in message
    assert "demo/t1" in message
    assert workspace["commit"][:12] in message
    assert "hermes gate verify unit" in message
    assert "--repo" in message

    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-missing"
    assert line["missing"] == ["unit"]
    assert line["would"] == "continue"
    assert line["enforce"] is True


def test_stale_receipt_asks_for_a_fresh_run(workspace):
    old = workspace["commit"]
    publish(workspace, preset="lint", commit=old)
    publish(workspace, preset="unit", commit=old)
    (workspace["repo"] / "mod.py").write_text("x = 2\n", encoding="utf-8")
    git(workspace["repo"], "commit", "-am", "change")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    assert "stale" in decision["message"]
    assert old[:12] in decision["message"]
    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-stale"
    assert sorted(line["stale"]) == ["lint", "unit"]
    assert line["missing"] == []


def test_uncommitted_edits_are_not_covered_by_a_receipt_at_head(workspace):
    publish(workspace, preset="lint")
    publish(workspace, preset="unit")
    (workspace["repo"] / "mod.py").write_text("x = 2\n", encoding="utf-8")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    assert decision["action"] == "continue"
    message = decision["message"]
    assert "uncommitted" in message
    assert "hermes gate verify lint" in message
    assert "hermes gate verify unit" in message
    (line,) = shadow_lines(workspace)
    assert line["code"] == "worktree-uncommitted"
    assert line["would"] == "continue"
    assert sorted(line["stale"]) == ["lint", "unit"]


def test_a_new_untracked_file_is_an_uncommitted_edit(workspace):
    publish(workspace, preset="lint")
    publish(workspace, preset="unit")
    (workspace["repo"] / "new.py").write_text("y = 1\n", encoding="utf-8")
    hook = enforce({"enforce": True})

    assert hook(**payload(changed_paths=["new.py"])) is not None
    assert shadow_lines(workspace)[-1]["code"] == "worktree-uncommitted"


@pytest.mark.parametrize("hidden", ["config", "skip-worktree", "assume-unchanged"])
def test_hidden_worktree_changes_are_uncommitted(workspace, hidden):
    publish(workspace, preset="lint")
    publish(workspace, preset="unit")
    repo = workspace["repo"]
    if hidden == "config":
        git(repo, "config", "status.showUntrackedFiles", "no")
        (repo / "new.py").write_text("y = 1\n", encoding="utf-8")
        changed = ["new.py"]
    else:
        git(repo, "update-index", f"--{hidden}", "mod.py")
        (repo / "mod.py").write_text("x = 2\n", encoding="utf-8")
        changed = ["mod.py"]
    hook = enforce({"enforce": True})

    assert hook(**payload(changed_paths=changed)) is not None
    assert shadow_lines(workspace)[-1]["code"] == "worktree-uncommitted"


def test_tampering_still_blocks_over_an_uncommitted_worktree(workspace):
    publish(workspace, preset="lint", tamper=True)
    (workspace["repo"] / "mod.py").write_text("x = 2\n", encoding="utf-8")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None and decision["decision"] == "block"
    assert shadow_lines(workspace)[-1]["code"] == "receipt-tampered"


def test_a_failing_receipt_is_not_a_passing_receipt(workspace):
    publish(workspace, preset="lint", exit_code=1)
    publish(workspace, preset="unit")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    assert "lint" in decision["message"]
    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-missing"
    assert line["missing"] == ["lint"]


@pytest.mark.parametrize("newest", [{"exit_code": 1}, {"timed_out": True}])
def test_a_newer_failure_outranks_an_older_pass(workspace, newest):
    publish(workspace, preset="unit")
    publish(workspace, preset="lint", ended=2.0)
    publish(workspace, preset="lint", ended=3.0, **newest)
    hook = enforce({"enforce": True})

    assert hook(**payload()) is not None
    assert shadow_lines(workspace)[-1]["missing"] == ["lint"]

    publish(workspace, preset="lint", ended=4.0)
    assert hook(**payload()) is None


def test_a_receipt_for_another_manifest_does_not_count(workspace):
    publish(workspace, preset="unit")
    publish(workspace, preset="lint", manifest_digest="sha256:" + "c" * 64)
    hook = enforce({"enforce": True})

    assert hook(**payload()) is not None
    assert shadow_lines(workspace)[-1]["missing"] == ["lint"]


def test_the_overlay_read_is_bounded_like_the_other_git_calls(workspace, monkeypatch: pytest.MonkeyPatch):
    (workspace["home"] / "worktree-gate.yaml").write_text("allow_repo_overlay: true\n", encoding="utf-8")
    seen: list[Any] = []
    real = manifest.run_git

    def spy(args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return real(args, **kwargs)

    monkeypatch.setattr(manifest, "run_git", spy)
    enforce({"enforce": True})(**payload())

    assert seen and set(seen) == {preverify.GIT_TIMEOUT_SECONDS}


def test_empty_changed_paths_never_asks(workspace):
    hook = enforce({"enforce": True})

    assert hook(**payload(changed_paths=[])) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "no-changes"
    assert line["would"] is None


def test_non_coding_turn_never_asks(workspace):
    hook = enforce({"enforce": True})

    assert hook(**payload(coding=False)) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "not-coding"
    assert line["would"] is None


def test_shadow_mode_is_the_default_and_never_returns_a_directive(workspace):
    hook = enforce()

    assert hook(**payload()) is None
    assert hook(**payload(attempt=1)) is None

    lines = shadow_lines(workspace)
    assert [line["code"] for line in lines] == ["receipt-missing", "receipt-missing"]
    assert all(line["would"] == "continue" for line in lines)
    assert all(line["enforce"] is False for line in lines)


def test_shadow_mode_records_a_would_be_block_without_blocking(workspace):
    publish(workspace, preset="lint", tamper=True)
    hook = enforce()

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-tampered"
    assert line["would"] == "block"


def test_tampered_receipt_fails_closed_under_enforce(workspace):
    path = publish(workspace, preset="lint", tamper=True)
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    assert decision["decision"] == "block"
    assert "RECEIPT_INVALID" in decision["reason"]
    assert path.name in decision["reason"]
    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-tampered"
    assert line["would"] == "block"


def test_foreign_key_receipt_is_absence_not_tampering(workspace):
    publish(workspace, preset="lint", foreign_key=True)
    publish(workspace, preset="unit")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    assert decision["action"] == "continue"
    assert "lint" in decision["message"]
    (line,) = shadow_lines(workspace)
    assert line["code"] == "receipt-missing"
    assert line["missing"] == ["lint"]


def test_unreadable_board_db_degrades_to_a_warning(workspace):
    workspace["db"].write_bytes(b"not a sqlite database")
    hook = enforce({"enforce": True})

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "context-unavailable"
    assert "kanban.db" in line["note"]
    assert line["would"] is None


def test_unreadable_evidence_dir_degrades_to_a_warning(workspace):
    if os.name == "nt":
        pytest.skip("Windows chmod does not make a directory unreadable")
    if os.geteuid() == 0:
        pytest.skip("root ignores directory modes")
    publish(workspace, preset="lint")
    receipts = workspace["state"] / "receipts"
    receipts.chmod(0o000)
    hook = enforce({"enforce": True})
    try:
        assert hook(**payload()) is None
    finally:
        receipts.chmod(0o700)

    (line,) = shadow_lines(workspace)
    assert line["code"] == "evidence-unreadable"
    assert "receipts" in line["note"]
    assert line["would"] is None


def test_unknown_task_is_silent(workspace):
    task_db(workspace["board_dir"], rows=[])
    hook = enforce({"enforce": True})

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "context-unavailable"
    assert line["would"] is None


def test_missing_board_manifest_is_silent(workspace):
    (workspace["board_dir"] / "orchestration.json").unlink()
    hook = enforce({"enforce": True})

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "context-unavailable"
    assert line["would"] is None


def test_no_board_env_is_silent(workspace, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HERMES_KANBAN_BOARD")
    hook = enforce({"enforce": True})

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "context-unavailable"
    assert line["would"] is None


def test_receipts_of_another_task_or_board_do_not_count(workspace):
    publish(workspace, preset="lint", task="t2")
    publish(workspace, preset="unit", board="other")
    hook = enforce({"enforce": True})

    decision = hook(**payload())

    assert decision is not None
    (line,) = shadow_lines(workspace)
    assert sorted(line["missing"]) == ["lint", "unit"]


def test_shadow_log_lives_in_the_state_dir_only(workspace):
    hook = enforce({"enforce": True})
    hook(**payload(changed_paths=[]))
    assert workspace["shadow"].is_file()
    assert not (workspace["repo"] / preverify.SHADOW_LOG_NAME).exists()


def test_a_receipt_at_head_from_an_older_attempt_still_counts(workspace):
    publish(workspace, preset="lint")
    publish(workspace, preset="unit")
    hook = enforce({"enforce": True})

    assert hook(**payload(attempt=2)) is None
    assert shadow_lines(workspace)[-1]["attempt"] == 2


def test_provides_hooks_matches_the_registered_hook():
    plugin = Path(__file__).resolve().parents[1] / "plugin.yaml"
    manifest = yaml.safe_load(plugin.read_text(encoding="utf-8"))
    assert manifest["provides_hooks"] == ["pre_verify"]
    assert manifest["config_schema"]["enforce"]["type"] == "bool"
    assert manifest["config_schema"]["enforce"]["default"] is False

    ctx = FakeCtx()
    preverify.register_hook(ctx)
    assert [name for name, _ in ctx.hooks] == manifest["provides_hooks"]


def test_package_register_exposes_the_hook_and_the_cli():
    import worktree_gate

    ctx = FakeCtx()
    worktree_gate.register(ctx)
    assert [name for name, _ in ctx.hooks] == ["pre_verify"]


@pytest.mark.parametrize("text", ["allow_repo_overlay: maybe\n", "state_dir: [unclosed\n"])
def test_package_register_survives_bad_shared_config_and_command_reports_config_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: Any, text: str
):
    import argparse

    import worktree_gate

    monkeypatch.setattr(preverify, "_CONFIG", preverify._CONFIG)
    root = tmp_path / "hermes"
    root.mkdir()
    (root / "worktree-gate.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_GATE_STATE_DIR", raising=False)
    ctx = FakeCtx()
    with caplog.at_level("WARNING", logger="worktree_gate.preverify"):
        worktree_gate.register(ctx)
    assert [name for name, _ in ctx.hooks] == ["pre_verify"]
    assert [name for name, _, _ in ctx.commands] == ["gate"]
    assert preverify._CONFIG.enforce is None
    assert any("enforce" in record.getMessage() for record in caplog.records)
    _, setup_fn, handler_fn = ctx.commands[0]
    parser = argparse.ArgumentParser()
    setup_fn(parser)
    args = parser.parse_args(["check", "--board", "demo"])
    assert handler_fn(args) == 2
    err = capsys.readouterr().err
    assert "CONFIG_INVALID" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("text", ["allow_repo_overlay: maybe\n", "state_dir: [unclosed\n"])
@pytest.mark.parametrize("host_config", [None, {"enforce": True}])
def test_broken_shared_config_returns_a_config_invalid_directive_inside_a_board_task(
    workspace, text: str, host_config: dict[str, Any] | None
):
    (workspace["home"] / "worktree-gate.yaml").write_text(text, encoding="utf-8")
    hook = enforce(host_config)

    decision = hook(**payload())

    assert decision is not None
    assert decision["action"] == "continue"
    assert "CONFIG_INVALID" in decision["message"]
    assert "worktree-gate.yaml" in decision["message"]
    (line,) = shadow_lines(workspace)
    assert line["code"] == "config-invalid"
    assert line["would"] == "continue"
    assert line["enforce"] is True


@pytest.mark.parametrize("host_config", [None, {"enforce": True}])
def test_broken_shared_config_outside_a_board_task_stays_silent(
    workspace, monkeypatch: pytest.MonkeyPatch, host_config: dict[str, Any] | None
):
    (workspace["home"] / "worktree-gate.yaml").write_text("allow_repo_overlay: maybe\n", encoding="utf-8")
    monkeypatch.delenv("HERMES_KANBAN_BOARD")
    hook = enforce(host_config)

    assert hook(**payload()) is None

    (line,) = shadow_lines(workspace)
    assert line["code"] == "context-unavailable"
    assert line["would"] is None


def test_fixed_shared_config_takes_effect_without_a_restart(workspace):
    path = workspace["home"] / "worktree-gate.yaml"
    path.write_text("allow_repo_overlay: maybe\n", encoding="utf-8")
    hook = enforce()

    assert hook(**payload()) is not None
    path.write_text("enforce: false\n", encoding="utf-8")

    assert hook(**payload()) is None
    assert shadow_lines(workspace)[-1]["enforce"] is False


def test_module_docstring_states_what_it_does_and_does_not():
    doc = preverify.__doc__ or ""
    for phrase in ("one advisory", "not a sandbox", "max_verify_nudges", "shadow"):
        assert phrase in doc, phrase
