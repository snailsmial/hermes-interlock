"""``reclaim`` retires a finished worktree without discarding unmerged state.

A reclaimed worktree is one whose branch is fully reachable from the board's
base ref and whose directory is clean. Anything else is refused, and the branch
is never deleted: only the checkout goes away.
"""

import json
import subprocess
from pathlib import Path

import pytest
from worktree_gate import cli


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", "main.txt")
    _git(repo, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "c")
    return repo


def _board(home: Path, repo: Path) -> Path:
    board_dir = home / "kanban" / "boards" / "demo"
    board_dir.mkdir(parents=True, exist_ok=True)
    path = board_dir / "orchestration.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "board_slug": "demo",
                "repo_root": str(repo),
                "base_ref": "refs/heads/main",
                "worktree_dir": ".worktrees",
                "branch_prefix": "wt/",
                "presets": {"unit": {"command": "true"}},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _worktree(repo: Path, task: str = "t1") -> Path:
    path = repo / ".worktrees" / task
    _git(repo, "worktree", "add", "-q", "-b", f"wt/{task}", str(path), "HEAD")
    return path


def _env(monkeypatch: pytest.MonkeyPatch, home: Path, state: Path) -> None:
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_GATE_STATE_DIR", str(state))
    for name in ("HERMES_PROFILE", "HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(name, raising=False)


def _run(args: list[str]) -> int:
    return cli.main(["reclaim", *args])


def test_reclaim_removes_a_merged_worktree_and_keeps_the_branch(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    work = _worktree(repo)
    _env(monkeypatch, home, state)
    base = ["t1", "--board", "demo", "--repo", str(repo), "--json"]

    assert _run([*base, "--apply"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply"] is True
    assert report["reclaimed"] == [str(work)]
    assert not work.exists()
    assert "refs/heads/wt/t1" in _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads")
    assert str(work) not in _git(repo, "worktree", "list", "--porcelain")

    assert _run([*base, "--apply"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["reclaimed"] == []
    assert [item["status"] for item in again["candidates"]] == ["absent"]
    assert "refs/heads/wt/t1" in _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads")


def test_reclaim_refuses_a_worktree_with_unmerged_commits(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    work = _worktree(repo)
    (work / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git(work, "add", "extra.txt")
    _git(work, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "extra")
    _env(monkeypatch, home, state)

    assert _run(["t1", "--board", "demo", "--repo", str(repo), "--apply"]) == 2
    err = capsys.readouterr().err
    assert "WORKTREE_DIVERGED" in err
    assert "wt/t1" in err and "1 commit" in err
    assert work.is_dir()
    assert "refs/heads/wt/t1" in _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads")


def test_reclaim_refuses_a_dirty_worktree(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    work = _worktree(repo)
    (work / "main.txt").write_text("dirty\n", encoding="utf-8")
    _env(monkeypatch, home, state)

    assert _run(["t1", "--board", "demo", "--repo", str(repo), "--apply"]) == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err
    assert work.is_dir()


def test_reclaim_refuses_untracked_file_hidden_by_config(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    work = _worktree(repo)
    _git(work, "config", "status.showUntrackedFiles", "no")
    unsaved = work / "unsaved.py"
    unsaved.write_text("work in progress\n", encoding="utf-8")
    _env(monkeypatch, home, state)

    assert _run(["t1", "--board", "demo", "--repo", str(repo), "--apply"]) == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err
    assert work.is_dir()
    assert unsaved.read_text(encoding="utf-8") == "work in progress\n"
    assert "refs/heads/wt/t1" in _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads")


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_reclaim_refuses_edit_hidden_by_index_flags(tmp_path, monkeypatch, capsys, flag):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    work = _worktree(repo)
    _git(work, "update-index", flag, "main.txt")
    (work / "main.txt").write_text("edited\n", encoding="utf-8")
    _env(monkeypatch, home, state)

    assert _run(["t1", "--board", "demo", "--repo", str(repo), "--apply"]) == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err
    assert work.is_dir()
    assert (work / "main.txt").read_text(encoding="utf-8") == "edited\n"
    assert "refs/heads/wt/t1" in _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads")


def test_reclaim_refuses_an_unregistered_directory_without_removing_anything(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    stale = _worktree(repo, "t1")
    stray = repo / ".worktrees" / "t2"
    stray.mkdir()
    _env(monkeypatch, home, state)

    assert _run(["--board", "demo", "--repo", str(repo), "--apply"]) == 2
    err = capsys.readouterr().err
    assert "WORKTREE_AMBIGUOUS" in err
    assert str(stray) in err
    assert stale.is_dir(), "a refusal must not remove the candidates it could judge"
    assert stray.is_dir()


def test_reclaim_plans_without_apply(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    work = _worktree(repo)
    _env(monkeypatch, home, state)

    assert _run(["--board", "demo", "--repo", str(repo), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply"] is False
    assert report["reclaimed"] == []
    assert report["candidates"][0]["status"] == "reclaimable"
    assert report["candidates"][0]["path"] == str(work)
    assert work.is_dir()
