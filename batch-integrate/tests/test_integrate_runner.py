"""The runner merges card branches only inside an ephemeral worktree."""

from __future__ import annotations

from pathlib import Path

import pytest
from batch_integrate import config, runner
from batch_integrate import manifest as board_manifest
from batch_integrate.errors import ContractError
from support import git, make_branch, make_repo, write_board


def _board(tmp_path: Path, repo: Path, **kwargs: object) -> board_manifest.BoardManifest:
    root = tmp_path / "home"
    path = write_board(root, repo, **kwargs)
    return board_manifest.load(path)


def _no_leftover_worktrees(repo: Path) -> bool:
    listing = git(repo, "worktree", "list", "--porcelain").stdout
    return "hermes-integrate-" not in listing


def test_merges_disjoint_branches_and_leaves_every_source_untouched(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    first = make_branch(repo, "card/alpha", {"alpha.txt": "alpha\n"})
    second = make_branch(repo, "card/beta", {"nested/beta.txt": "beta\n"})
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "test -f alpha.txt && test -f nested/beta.txt"}},
    )
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")

    main_before = git(repo, "rev-parse", "main").stdout.strip()
    status_before = git(repo, "status", "--porcelain").stdout

    result = runner.integrate(board, ["card/alpha", "card/beta"], "verify", settings=settings)

    assert result.exit_code == 0
    assert result.error == ""
    assert result.timed_out is False
    assert result.preset == "verify"
    assert result.branches == ("card/alpha", "card/beta")
    assert result.merged_head and result.merged_head != main_before
    assert result.cleaned is True
    assert Path(result.temp_dir).exists() is False
    assert Path(result.temp_dir).parent == tmp_path / "tmp"

    assert git(repo, "rev-parse", "main").stdout.strip() == main_before
    assert git(repo, "rev-parse", "card/alpha").stdout.strip() == first
    assert git(repo, "rev-parse", "card/beta").stdout.strip() == second
    assert git(repo, "status", "--porcelain").stdout == status_before == ""
    assert _no_leftover_worktrees(repo)


def test_conflicting_branches_abort_cleanly_and_leave_no_half_merge(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/one", {"shared.txt": "one\n"})
    make_branch(repo, "card/two", {"shared.txt": "two\n"})
    board = _board(tmp_path, repo)
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")
    main_before = git(repo, "rev-parse", "main").stdout.strip()
    branches_before = {name: git(repo, "rev-parse", name).stdout.strip() for name in ("card/one", "card/two")}

    result = runner.integrate(board, ["card/one", "card/two"], "verify", settings=settings)

    assert result.exit_code != 0
    assert result.error == "MERGE_CONFLICT"
    assert result.conflict_paths == ("shared.txt",)
    assert result.merged_head == ""
    assert result.cleaned is True
    assert Path(result.temp_dir).exists() is False
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert git(repo, "status", "--porcelain").stdout == ""
    assert git(repo, "rev-parse", "main").stdout.strip() == main_before
    for name, sha in branches_before.items():
        assert git(repo, "rev-parse", name).stdout.strip() == sha
    assert _no_leftover_worktrees(repo)


def test_a_failing_preset_fails_the_run_and_still_cleans_up(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/green", {"green.txt": "ok\n"})
    board = _board(tmp_path, repo, presets={"verify": {"command": "exit 7"}})
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")

    result = runner.integrate(board, ["card/green"], "verify", settings=settings)

    assert result.exit_code == 7
    assert result.error == ""
    assert result.merged_head
    assert result.cleaned is True
    assert Path(result.temp_dir).exists() is False
    assert _no_leftover_worktrees(repo)


def test_unknown_branch_and_preset_fail_before_creating_a_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/real", {"real.txt": "ok\n"})
    board = _board(tmp_path, repo, presets={"check": {"command": "true"}})
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")

    with pytest.raises(ContractError) as missing_branch:
        runner.integrate(board, ["card/ghost"], "check", settings=settings)
    assert missing_branch.value.code == "BRANCH_UNKNOWN"

    with pytest.raises(ContractError) as missing_preset:
        runner.integrate(board, ["card/real"], "nope", settings=settings)
    assert missing_preset.value.code == "PRESET_UNKNOWN"

    assert not (tmp_path / "tmp").exists() or not any((tmp_path / "tmp").iterdir())
    assert _no_leftover_worktrees(repo)


def test_the_preset_runs_through_the_platform_seam_and_reports_its_real_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/seam", {"seam.txt": "ok\n"})
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "custom-preset --flag", "timeout_seconds": 10}},
    )
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")
    calls: list[tuple[str, dict[str, object]]] = []

    class FakePlatform:
        def supervise(self, command: str, **kwargs: object) -> tuple[int, bool]:
            calls.append((command, kwargs))
            return 7, False

        def lock_exclusive(self, fd: int, **kwargs: object) -> None:
            return None

        def write_lock_owner(self, fd: int, text: str) -> None:
            return None

        def unlock(self, fd: int) -> None:
            return None

    monkeypatch.setattr(runner._platform, "current", lambda: FakePlatform())

    result = runner.integrate(board, ["card/seam"], "verify", settings=settings, env={"PATH": "/usr/bin:/bin"})

    assert result.exit_code == 7
    assert result.error == ""
    assert result.timed_out is False
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command == "custom-preset --flag"
    assert kwargs["timeout"] == 10
    assert kwargs["grace_seconds"] == runner.GRACE_SECONDS
    assert kwargs["env"]["HERMES_INTEGRATION"] == "1"
    assert Path(str(kwargs["cwd"])).name == "worktree"
    assert _no_leftover_worktrees(repo)


def test_a_shell_that_cannot_start_is_a_named_contract_error_and_still_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/noshell", {"noshell.txt": "ok\n"})
    board = _board(tmp_path, repo)
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")

    class MissingShell:
        def supervise(self, command: str, **kwargs: object) -> tuple[int, bool]:
            raise ContractError("POSIX_SHELL_MISSING", "no POSIX shell found")

        def lock_exclusive(self, fd: int, **kwargs: object) -> None:
            return None

        def write_lock_owner(self, fd: int, text: str) -> None:
            return None

        def unlock(self, fd: int) -> None:
            return None

    monkeypatch.setattr(runner._platform, "current", lambda: MissingShell())

    with pytest.raises(ContractError) as exc:
        runner.integrate(board, ["card/noshell"], "verify", settings=settings)

    assert exc.value.code == "POSIX_SHELL_MISSING"
    assert _no_leftover_worktrees(repo)
    temp_root = tmp_path / "tmp"
    assert not temp_root.exists() or not any(temp_root.iterdir())


def test_keep_leaves_the_worktree_for_inspection_and_reports_why(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/kept", {"kept.txt": "ok\n"})
    board = _board(tmp_path, repo)
    settings = config.Settings(tmp_worktree_root=str(tmp_path / "tmp"), state_dir=tmp_path / "state")

    result = runner.integrate(board, ["card/kept"], "verify", settings=settings, keep=True)

    worktree = Path(result.temp_dir) / "worktree"
    assert result.cleaned is False
    assert worktree.is_dir()
    assert (worktree / "kept.txt").read_text(encoding="utf-8") == "ok\n"
    git(repo, "worktree", "remove", "--force", str(worktree))
    assert _no_leftover_worktrees(repo)
