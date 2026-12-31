"""The declared CLI surface behaves, including the gh opt-in rule."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from batch_integrate import cli, config, pr_metadata, runner
from support import evidence_material, git, make_branch, make_key, make_repo, write_board, write_receipt

MINIMAL = {
    "run": ["run", "--branch", "card/a", "--preset", "verify"],
    "pr-metadata": ["pr-metadata", "--head", "0" * 40],
    "pr-check": ["pr-check", "--title", "feat: x", "--body-file", "BODY", "--head", "0" * 40],
}


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="hermes-integrate")
    cli.setup(parser)
    return parser.parse_args(argv)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for name in ("HERMES_GATE_EVIDENCE_KEY_FILE", "HERMES_EVIDENCE_DIR", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(name, raising=False)


def _repo_with_cards(tmp_path: Path) -> tuple[Path, Path]:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/a", {"a.txt": "a\n"}, message="feat(alpha): add a")
    make_branch(repo, "card/b", {"b.txt": "b\n"}, message="feat(beta): add b")
    board = write_board(
        tmp_path / "home",
        repo,
        presets={"verify": {"command": "test -f a.txt && test -f b.txt"}},
        pr_metadata={"labels": ["ai-bot"]},
    )
    return repo, board


def test_setup_declares_every_command() -> None:
    assert cli.COMMANDS == ("run", "pr-metadata", "pr-check")
    for command in cli.COMMANDS:
        assert parse(list(MINIMAL[command])).command == command


def test_run_reports_the_merged_head_and_the_preset_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, board = _repo_with_cards(tmp_path)

    code = cli.dispatch(
        parse(["run", "--manifest", str(board), "--branch", "card/a", "--branch", "card/b", "--preset", "verify"])
    )

    output = capsys.readouterr().out
    assert code == 0
    assert "exit 0" in output
    merged = output.split("merged ", 1)[1].split()[0]
    assert merged != git(repo, "rev-parse", "main").stdout.strip()
    assert git(repo, "cat-file", "-e", f"{merged}^{{commit}}").returncode == 0
    assert not any(path.name.startswith("hermes-integrate-") for path in tmp_path.iterdir())


def test_run_reports_a_conflict_with_a_non_zero_exit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/one", {"shared.txt": "one\n"})
    make_branch(repo, "card/two", {"shared.txt": "two\n"})
    board = write_board(tmp_path / "home", repo)

    code = cli.dispatch(
        parse(["run", "--manifest", str(board), "--branch", "card/one", "--branch", "card/two", "--preset", "verify"])
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "MERGE_CONFLICT" in captured.out
    assert "shared.txt" in captured.out
    assert "preset verify exit" not in captured.out
    assert "preset verify did not run" in captured.out
    assert git(repo, "status", "--porcelain").stdout == ""


def test_run_reports_a_contract_error_as_exit_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _repo, board = _repo_with_cards(tmp_path)

    code = cli.dispatch(parse(["run", "--manifest", str(board), "--branch", "card/ghost", "--preset", "verify"]))

    assert code == 2
    assert "BRANCH_UNKNOWN" in capsys.readouterr().err


def test_pr_metadata_without_receipts_is_labeled_as_the_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()

    code = cli.dispatch(parse(["pr-metadata", "--manifest", str(board), "--head", head, "--branch", "card/a"]))

    output = capsys.readouterr().out
    assert code == 0
    assert "Fallback (pre-receipt path)" in output
    assert "## Evidence" in output
    assert "feat(alpha): add a" in output


def test_pr_metadata_cites_a_verified_receipt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()
    key_path = tmp_path / "receipt.key"
    key = make_key(key_path)
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit=head, preset="verify", **evidence_material(board, repo, head))
    monkeypatch.setenv("HERMES_GATE_EVIDENCE_KEY_FILE", str(key_path))

    code = cli.dispatch(
        parse(
            [
                "pr-metadata",
                "--manifest",
                str(board),
                "--head",
                head,
                "--branch",
                "card/a",
                "--evidence-dir",
                str(evidence),
                "--json",
            ]
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["fallback"] is False
    assert payload["presets"] == ["verify"]
    assert payload["commit"] == head
    assert "Verified `worktree-gate` receipts" in payload["body"]


def test_pr_metadata_writes_a_body_file_and_never_calls_gh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()
    calls: list[object] = []
    monkeypatch.setattr(pr_metadata, "open_pull_request", lambda meta, **kwargs: calls.append(meta))
    out = tmp_path / "body.md"

    code = cli.dispatch(
        parse(["pr-metadata", "--manifest", str(board), "--head", head, "--branch", "card/a", "--out", str(out)])
    )

    capsys.readouterr()
    assert code == 0
    assert calls == []
    assert "## Summary" in out.read_text(encoding="utf-8")


def test_open_pr_calls_gh_only_with_the_explicit_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()
    calls: list[pr_metadata.Metadata] = []
    monkeypatch.setattr(pr_metadata, "open_pull_request", lambda meta, **kwargs: calls.append(meta))

    code = cli.dispatch(
        parse(["pr-metadata", "--manifest", str(board), "--head", head, "--branch", "card/a", "--open-pr"])
    )

    capsys.readouterr()
    assert code == 0
    assert len(calls) == 1
    assert calls[0].title == "feat(alpha): add a"
    assert calls[0].base_ref == "refs/heads/main"


def test_run_distinguishes_a_missing_shell_from_a_failed_preset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from batch_integrate import _platform
    from batch_integrate.errors import ContractError

    repo, board = _repo_with_cards(tmp_path)
    real_current = _platform.current

    class MissingShell:
        def supervise(self, command: str, **kwargs: object) -> tuple[int, bool]:
            raise ContractError("POSIX_SHELL_MISSING", "no POSIX shell found")

        def lock_exclusive(self, fd: int, **kwargs: object) -> None:
            return None

        def write_lock_owner(self, fd: int, text: str) -> None:
            return None

        def unlock(self, fd: int) -> None:
            return None

    monkeypatch.setattr(_platform, "current", lambda: MissingShell())
    missing_code = cli.dispatch(parse(["run", "--manifest", str(board), "--branch", "card/a", "--preset", "verify"]))
    missing = capsys.readouterr()
    assert missing_code == 2
    assert "POSIX_SHELL_MISSING" in missing.err
    assert "preset verify" not in missing.out

    failing_board = write_board(
        tmp_path / "failing-home",
        repo,
        presets={"verify": {"command": "exit 7"}},
    )
    monkeypatch.setattr(_platform, "current", real_current)
    failed_code = cli.dispatch(
        parse(["run", "--manifest", str(failing_board), "--branch", "card/a", "--preset", "verify"])
    )
    failed = capsys.readouterr()
    assert failed_code == 1
    assert "preset verify exit 7" in failed.out
    assert "POSIX_SHELL_MISSING" not in failed.err


def test_pr_metadata_accepts_a_receipt_key_checked_by_a_private_windows_acl(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from batch_integrate import _platform

    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()
    key_path = tmp_path / "receipt.key"
    key = make_key(key_path)
    key_path.chmod(0o666)
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit=head, preset="verify", **evidence_material(board, repo, head))
    monkeypatch.setenv("HERMES_GATE_EVIDENCE_KEY_FILE", str(key_path))
    monkeypatch.setattr(_platform, "current", lambda: _platform.WindowsPlatform())
    monkeypatch.setattr(_platform, "_windows_acl_is_private", lambda path: True)

    code = cli.dispatch(
        parse(
            [
                "pr-metadata",
                "--manifest",
                str(board),
                "--head",
                head,
                "--branch",
                "card/a",
                "--evidence-dir",
                str(evidence),
                "--json",
            ]
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["fallback"] is False
    assert payload["presets"] == ["verify"]
    assert payload["commit"] == head


def test_pr_check_reports_every_violation_with_exit_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()
    body = tmp_path / "body.md"
    body.write_text("## Summary\n\n- only one section\n", encoding="utf-8")

    code = cli.dispatch(
        parse(
            ["pr-check", "--manifest", str(board), "--title", "Update things", "--body-file", str(body), "--head", head]
        )
    )

    output = capsys.readouterr().out
    assert code == 1
    assert "TITLE_INVALID" in output
    assert "BODY_MISSING_SECTION" in output


def test_pr_check_passes_a_conventional_title_and_a_complete_body(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, board = _repo_with_cards(tmp_path)
    head = git(repo, "rev-parse", "card/a").stdout.strip()
    body = tmp_path / "body.md"
    body.write_text("## Summary\n\n- one\n\n## Evidence\n\n- two\n\n## Merge Danger\n\n- none\n", encoding="utf-8")

    code = cli.dispatch(
        parse(
            [
                "pr-check",
                "--manifest",
                str(board),
                "--title",
                "feat(alpha): add a",
                "--body-file",
                str(body),
                "--head",
                head,
                "--json",
            ]
        )
    )

    assert code == 0
    assert json.loads(capsys.readouterr().out) == []


def test_register_registers_the_integrate_cli() -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    ctx = type("Ctx", (), {"register_cli_command": lambda self, *a, **k: calls.append((a, k))})()

    from batch_integrate import register as register_plugin

    register_plugin(ctx)

    assert calls[0][0][0] == "integrate"
    assert calls[0][0][2] is cli.setup
    assert calls[0][0][3] is cli.dispatch


def test_pr_metadata_resolves_branch_ref_to_full_commit_for_receipt_lookup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, board = _repo_with_cards(tmp_path)
    full_head = git(repo, "rev-parse", "card/a").stdout.strip()
    key_path = tmp_path / "receipt.key"
    key = make_key(key_path)
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit=full_head, preset="verify", **evidence_material(board, repo, full_head))
    monkeypatch.setenv("HERMES_GATE_EVIDENCE_KEY_FILE", str(key_path))

    code = cli.dispatch(
        parse(
            [
                "pr-metadata",
                "--manifest",
                str(board),
                "--head",
                "card/a",
                "--branch",
                "card/a",
                "--evidence-dir",
                str(evidence),
                "--json",
            ]
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["commit"] == full_head
    assert payload["fallback"] is False
    assert payload["presets"] == ["verify"]


def test_dispatch_returns_exit_two_on_unknown_command(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.dispatch(argparse.Namespace(command="bogus"))

    assert code == 2
    assert "unknown command" in capsys.readouterr().err


def test_config_and_runner_env_filtering_handle_host_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "hermes"
    root.mkdir()
    (root / "batch-integrate.yaml").write_text("default_pr_label: null\ndefault_pr_draft: 'false'\n", encoding="utf-8")

    settings = config.load_settings(root=root)

    assert settings.default_pr_label == ""
    assert settings.default_pr_draft is False

    monkeypatch.setenv("HERMES_TEST_SECRET_DO_NOT_LEAK", "secret")
    assert "HERMES_TEST_SECRET_DO_NOT_LEAK" not in runner._filtered_env(None)
