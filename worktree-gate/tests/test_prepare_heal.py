"""CLI contract for ``prepare`` and ``heal``: materialize and repair task worktrees."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from worktree_gate import cli


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, text=True)
    git(path, "config", "user.email", "gate@example.invalid")
    git(path, "config", "user.name", "Gate Test")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    git(path, "add", "README.md")
    git(path, "commit", "-m", "init")
    return path


@pytest.fixture
def hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_GATE_STATE_DIR", raising=False)
    return root


def write_manifest(root: Path, repo: Path, **extra) -> Path:
    board_dir = root / "kanban" / "boards" / "demo"
    board_dir.mkdir(parents=True)
    data = {
        "schema_version": 2,
        "board_slug": "demo",
        "repo_root": str(repo),
        "base_ref": "refs/heads/main",
        "presets": {"unit": {"command": "true"}},
    }
    data.update(extra)
    (board_dir / "orchestration.json").write_text(json.dumps(data), encoding="utf-8")
    return board_dir


def worktree_path(repo: Path, task: str) -> Path:
    return repo / ".worktrees" / task


def test_prepare_materializes_worktree_from_manifest(hermes_home: Path, repo: Path) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_abc", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_abc")
    assert path.is_dir()
    assert (path / "README.md").is_file()
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "wt/t_abc"


def test_prepare_twice_is_idempotent(hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_idem", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_idem")
    (path / "local.txt").write_text("keep me\n", encoding="utf-8")
    before = head(path)
    capsys.readouterr()

    assert cli.main(["prepare", "t_idem", "--board", "demo"]) == 0
    out = capsys.readouterr().out
    assert str(path) in out
    assert "unchanged" in out
    assert (path / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert head(path) == before
    assert sorted(p.name for p in (repo / ".worktrees").iterdir()) == ["t_idem"]


def test_prepare_without_manifest_uses_python_defaults(hermes_home: Path, repo: Path) -> None:
    assert cli.main(["prepare", "t_default", "--repo", str(repo)]) == 0
    path = worktree_path(repo, "t_default")
    assert path.is_dir()
    assert (path / "README.md").is_file()
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "wt/t_default"


def test_prepare_with_board_but_no_manifest_fails_closed(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    assert cli.main(["prepare", "t_empty", "--board", "demo", "--repo", str(repo)]) == 2
    assert "MANIFEST_MISSING" in capsys.readouterr().err
    assert not worktree_path(repo, "t_empty").exists()


def test_prepare_failure_leaves_no_partial_worktree(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo, base_ref="refs/heads/missing")
    rc = cli.main(["prepare", "t_badbase", "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert err.count("\n") == 1, err
    assert "MANIFEST_INVALID" in err
    assert not worktree_path(repo, "t_badbase").exists()
    assert git(repo, "branch", "--list", "wt/t_badbase").stdout.strip() == ""


@pytest.mark.parametrize("task", ["../escape", "a/b", ".", "", "v1.2", "a..b", "foo.lock"])
def test_prepare_rejects_unsafe_task_names(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture, task: str
) -> None:
    write_manifest(hermes_home, repo)
    rc = cli.main(["prepare", task, "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert err.count("\n") == 1, err
    assert "TASK_INVALID" in err
    assert not (repo.parent / "escape").exists()
    assert not worktree_path(repo, "a").exists()


def test_prepare_rejects_dash_task_after_double_dash(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    rc = cli.main(["prepare", "--board", "demo", "--", "-rf"])
    err = capsys.readouterr().err
    assert rc != 0
    assert err.count("\n") == 1, err
    assert "TASK_INVALID" in err


def test_prepare_refuses_a_foreign_directory_without_touching_it(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    path = worktree_path(repo, "t_foreign")
    path.mkdir(parents=True)
    (path / "keep.txt").write_text("mine\n", encoding="utf-8")
    rc = cli.main(["prepare", "t_foreign", "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert err.count("\n") == 1, err
    assert "WORKTREE_INTERRUPTED" in err
    assert (path / "keep.txt").read_text(encoding="utf-8") == "mine\n"


def test_heal_recreates_deleted_worktree(hermes_home: Path, repo: Path) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_heal", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_heal")
    shutil.rmtree(path)
    git(repo, "worktree", "prune")

    assert cli.main(["heal", "t_heal", "--board", "demo"]) == 0
    assert (path / "README.md").is_file()
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "wt/t_heal"


def test_heal_recreates_deleted_worktree_with_stale_registration(hermes_home: Path, repo: Path) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_stale", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_stale")
    shutil.rmtree(path)  # no `git worktree prune`: the registration is left behind

    assert cli.main(["heal", "t_stale", "--board", "demo"]) == 0
    assert (path / "README.md").is_file()
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "wt/t_stale"


def test_heal_refuses_when_worktree_has_commits(hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_commits", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_commits")
    (path / "work.txt").write_text("work\n", encoding="utf-8")
    git(path, "add", "work.txt")
    git(path, "commit", "-m", "task work")
    before = head(path)

    rc = cli.main(["heal", "t_commits", "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert err.count("\n") == 1, err
    assert "WORKTREE_DIVERGED" in err
    assert "commit" in err
    assert head(path) == before
    assert (path / "work.txt").is_file()


def test_heal_keeps_uncommitted_changes(hermes_home: Path, repo: Path) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_dirty", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_dirty")
    (path / "README.md").write_text("local edit\n", encoding="utf-8")

    assert cli.main(["heal", "t_dirty", "--board", "demo"]) == 0
    assert (path / "README.md").read_text(encoding="utf-8") == "local edit\n"


def test_heal_on_healthy_worktree_is_a_noop(hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_ok", "--board", "demo"]) == 0
    capsys.readouterr()
    assert cli.main(["heal", "t_ok", "--board", "demo"]) == 0
    out = capsys.readouterr().out
    assert "healthy" in out


def test_help_text_describes_implemented_behaviour(capsys: pytest.CaptureFixture) -> None:
    for command, expected in (("prepare", "idempotent"), ("heal", "discard")):
        with pytest.raises(SystemExit) as exc:
            cli.main([command, "--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out.lower()
        assert expected in out, out
        assert "not implemented" not in out


def test_prepare_honors_non_slash_branch_prefix(hermes_home: Path, repo: Path) -> None:
    write_manifest(hermes_home, repo, branch_prefix="wt-")
    assert cli.main(["prepare", "t_pref", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_pref")
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "wt-t_pref"


def test_prepare_inside_linked_worktree_targets_primary_repo(
    hermes_home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli.main(["prepare", "t_outer", "--repo", str(repo)]) == 0
    outer = worktree_path(repo, "t_outer")
    monkeypatch.chdir(outer)

    assert cli.main(["prepare", "t_inner"]) == 0
    assert worktree_path(repo, "t_inner").is_dir()
    assert not (outer / ".worktrees").exists()


def test_prepare_and_heal_refuse_branch_checked_out_elsewhere(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    elsewhere = repo / ".worktrees" / "other_dir"
    git(repo, "worktree", "add", "-b", "wt/t_else", str(elsewhere), "refs/heads/main")

    for subcmd in ("prepare", "heal"):
        rc = cli.main([subcmd, "t_else", "--board", "demo"])
        err = capsys.readouterr().err
        assert rc != 0
        assert "WORKTREE_INTERRUPTED" in err
        assert str(elsewhere) in err
        assert not worktree_path(repo, "t_else").exists()


@pytest.mark.parametrize("mode", ["wrong_branch", "detached"])
def test_prepare_and_heal_refuse_wrong_branch_or_detached(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture, mode: str
) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_state", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_state")
    if mode == "wrong_branch":
        git(path, "checkout", "-b", "other-branch")
    else:
        git(path, "checkout", "--detach")

    for subcmd in ("prepare", "heal"):
        rc = cli.main([subcmd, "t_state", "--board", "demo"])
        err = capsys.readouterr().err
        assert rc != 0
        assert "WORKTREE_INTERRUPTED" in err


def test_heal_repairs_moved_worktree_before_prune_and_preserves_edits(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    old_path = repo / ".worktrees" / "t_old"
    git(repo, "worktree", "add", "-b", "wt/t_moved", str(old_path), "refs/heads/main")
    target = worktree_path(repo, "t_moved")
    shutil.move(str(old_path), str(target))
    (target / "README.md").write_text("unsaved\n", encoding="utf-8")

    assert cli.main(["heal", "t_moved", "--board", "demo"]) == 0
    out = capsys.readouterr().out
    assert "dirty" in out
    assert (target / "README.md").read_text(encoding="utf-8") == "unsaved\n"
    registered = [
        Path(line[len("worktree ") :]).resolve()
        for line in git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
        if line.startswith("worktree ")
    ]
    assert target.resolve() in registered


def test_heal_does_not_repair_unregistered_diverged_or_wrong_branch_worktree(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    old_div = repo / ".worktrees" / "t_old_div"
    git(repo, "worktree", "add", "-b", "wt/t_stale_div", str(old_div), "refs/heads/main")
    (old_div / "work.txt").write_text("work\n", encoding="utf-8")
    git(old_div, "add", "work.txt")
    git(old_div, "commit", "-m", "ahead")
    target_div = worktree_path(repo, "t_stale_div")
    shutil.move(str(old_div), str(target_div))

    rc = cli.main(["heal", "t_stale_div", "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "WORKTREE_DIVERGED" in err
    registered = [
        Path(line[len("worktree ") :]).resolve()
        for line in git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
        if line.startswith("worktree ")
    ]
    assert target_div.resolve() not in registered

    old_wrong = repo / ".worktrees" / "t_old_wrong"
    git(repo, "worktree", "add", "-b", "wrong_name", str(old_wrong), "refs/heads/main")
    target_wrong = worktree_path(repo, "t_stale_wrong")
    shutil.move(str(old_wrong), str(target_wrong))

    rc = cli.main(["heal", "t_stale_wrong", "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "WORKTREE_INTERRUPTED" in err
    registered = [
        Path(line[len("worktree ") :]).resolve()
        for line in git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
        if line.startswith("worktree ")
    ]
    assert target_wrong.resolve() not in registered


def test_prepare_reattaches_diverged_branch_while_heal_refuses_idempotently(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    assert cli.main(["prepare", "t_div", "--board", "demo"]) == 0
    path = worktree_path(repo, "t_div")
    (path / "work.txt").write_text("work\n", encoding="utf-8")
    git(path, "add", "work.txt")
    git(path, "commit", "-m", "task commit")
    committed = head(path)
    shutil.rmtree(path)
    git(repo, "worktree", "prune")

    for _ in range(2):
        rc = cli.main(["heal", "t_div", "--board", "demo"])
        err = capsys.readouterr().err
        assert rc != 0
        assert "WORKTREE_DIVERGED" in err
        assert not path.exists()

    assert cli.main(["prepare", "t_div", "--board", "demo"]) == 0
    out = capsys.readouterr().out
    assert "reattached" in out
    assert head(path) == committed

    assert cli.main(["prepare", "t_div", "--board", "demo"]) == 0
    assert "unchanged" in capsys.readouterr().out


def test_prepare_and_heal_preserve_dangling_symlink(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    (repo / ".worktrees").mkdir(parents=True)
    link = worktree_path(repo, "t_sym")
    link.symlink_to(repo / "nonexistent_target")

    for subcmd in ("prepare", "heal"):
        rc = cli.main([subcmd, "t_sym", "--board", "demo"])
        err = capsys.readouterr().err
        assert rc != 0
        assert "WORKTREE_INTERRUPTED" in err
        assert link.is_symlink()


def test_prepare_cleans_created_branch_on_worktree_add_failure(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture
) -> None:
    write_manifest(hermes_home, repo)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    rc = cli.main(["prepare", "t_hookfail", "--board", "demo"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "WORKTREE_CREATE_FAILED" in err
    assert not worktree_path(repo, "t_hookfail").exists()
    assert git(repo, "branch", "--list", "wt/t_hookfail").stdout.strip() == ""


@pytest.mark.parametrize("legacy_encoding", [False, True])
def test_unicode_git_output_prepare_twice_is_idempotent(
    hermes_home: Path,
    repo: Path,
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    legacy_encoding: bool,
) -> None:
    unicode_repo = repo.rename(repo.with_name("dự-án-日本語"))
    write_manifest(hermes_home, unicode_repo)
    if legacy_encoding:
        # platform: emulate the Windows ANSI subprocess default on every CI OS.
        monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")

    assert cli.main(["prepare", "t_unicode", "--board", "demo"]) == 0
    path = worktree_path(unicode_repo, "t_unicode")
    assert (path / "README.md").read_text(encoding="utf-8") == "hello\n"
    (path / "local.txt").write_text("keep me\n", encoding="utf-8")
    before = head(path)
    capsys.readouterr()

    assert cli.main(["prepare", "t_unicode", "--board", "demo"]) == 0
    assert "unchanged" in capsys.readouterr().out
    assert (path / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert head(path) == before


@pytest.mark.parametrize("exit_code", [0, 1])
def test_unicode_git_output_checkout_hook_with_legacy_bytes(
    hermes_home: Path, repo: Path, capsys: pytest.CaptureFixture, exit_code: int
) -> None:
    write_manifest(hermes_home, repo)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(
        f"#!/bin/sh\nprintf '\\351chec\\n'\nprintf '\\351chec\\n' >&2\nexit {exit_code}\n", encoding="ascii"
    )
    hook.chmod(0o755)
    rc = cli.main(["prepare", "t_legacy", "--board", "demo"])
    captured = capsys.readouterr()
    if exit_code:
        assert rc != 0
        assert "WORKTREE_CREATE_FAILED" in captured.err
        assert not worktree_path(repo, "t_legacy").exists()
        assert git(repo, "branch", "--list", "wt/t_legacy").stdout.strip() == ""
    else:
        assert rc == 0
        assert worktree_path(repo, "t_legacy").is_dir()
        assert cli.main(["prepare", "t_legacy", "--board", "demo"]) == 0
        assert "unchanged" in capsys.readouterr().out
