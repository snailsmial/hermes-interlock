"""One real board and preset driven through both ``worktree-gate`` and ``batch-integrate``.

Both plugins consume the same ``worktree-gate.yaml`` settings as data. This
contract test proves that a receipt written by ``hermes gate verify`` for a
board/preset is found and cited by ``hermes integrate pr-metadata`` without any
environment override, and that ``integrate run`` accepts the same board/preset.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE_DIR = ROOT / "worktree-gate"
INTEGRATE_DIR = ROOT / "batch-integrate"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "dev")
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(
        path,
        "-c",
        "user.name=gate",
        "-c",
        "user.email=gate@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "chore: seed",
    )
    _git(path, "branch", "card/alpha")
    return _git(path, "rev-parse", "HEAD")


def test_one_board_and_preset_through_gate_verify_and_integrate(tmp_path: Path) -> None:
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    head = _repo(repo)
    board_dir = home / "kanban" / "boards" / "demo"
    board_dir.mkdir(parents=True)
    (board_dir / "orchestration.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "board_slug": "demo",
                "repo_root": str(repo),
                "base_ref": "refs/heads/dev",
                "presets": {"verify": {"command": "true", "timeout_seconds": 30}},
            }
        ),
        encoding="utf-8",
    )
    keygen = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from worktree_gate import evidence; evidence.keygen(sys.argv[2])",
            str(GATE_DIR),
            str(state / "receipt.key"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert keygen.returncode == 0
    (home / "worktree-gate.yaml").write_text(
        f"state_dir: {state}\nevidence_key_file: {state / 'receipt.key'}\n", encoding="utf-8"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "HERMES_PROFILE": "builder",
        "HERMES_KANBAN_TASK": "t-contract",
    }
    gate_env = dict(env, PYTHONPATH=str(GATE_DIR))
    verify = subprocess.run(
        [sys.executable, "-m", "worktree_gate.cli", "verify", "verify", "--board", "demo", "--task", "t1"],
        cwd=str(GATE_DIR),
        env=gate_env,
        capture_output=True,
        text=True,
    )
    assert verify.returncode == 0, (verify.stdout, verify.stderr)
    assert json.loads(verify.stdout)["commit"] == head
    assert list((state / "receipts").glob("*.json"))

    integrate_env = dict(env, PYTHONPATH=str(INTEGRATE_DIR))
    metadata = subprocess.run(
        [
            sys.executable,
            "-m",
            "batch_integrate.cli",
            "pr-metadata",
            "--board",
            "demo",
            "--head",
            head,
            "--branch",
            "card/alpha",
            "--json",
        ],
        cwd=str(INTEGRATE_DIR),
        env=integrate_env,
        capture_output=True,
        text=True,
    )
    assert metadata.returncode == 0, (metadata.stdout, metadata.stderr)
    payload = json.loads(metadata.stdout)
    assert payload["fallback"] is False
    assert payload["presets"] == ["verify"]
    assert payload["receipts"]
    assert "`verify`: exit 0" in payload["body"]
    assert "Presets covered: `verify`" in payload["body"]

    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "batch_integrate.cli",
            "run",
            "--board",
            "demo",
            "--branch",
            "card/alpha",
            "--preset",
            "verify",
            "--json",
        ],
        cwd=str(INTEGRATE_DIR),
        env=integrate_env,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    summary = json.loads(run.stdout)
    assert summary["exit_code"] == 0
    assert summary["cleaned"] is True
    assert (state / "verify.lock").exists()
