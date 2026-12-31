"""One real board and preset driven through both ``worktree-gate`` and ``batch-integrate``.

Both plugins consume the same ``worktree-gate.yaml`` settings as data. This
contract test proves that a receipt written by ``hermes gate verify`` for a
board/preset is found and cited by ``hermes integrate pr-metadata`` without any
environment override, and that ``integrate run`` accepts the same board/preset.
"""

from __future__ import annotations

import hashlib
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


OVERLAY_BLOB = (
    b'{\r\n  "presets": {\r\n'
    b'    "overlay-verify": {"command": "true", "timeout_seconds": 30}\r\n'
    b"  }\r\n}\r\n"
)


def _overlay_case(tmp_path: Path, *, allow_overlay: bool) -> tuple[Path, Path, str, str, bytes]:
    """Board, repo with an overlay blob at base_ref, key, and expected receipt digest."""
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    overlay_path = repo / ".hermes" / "presets" / "demo.json"
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_bytes(OVERLAY_BLOB)
    _git(repo, "add", "README.md", ".hermes/presets/demo.json")
    _git(
        repo,
        "-c",
        "user.name=gate",
        "-c",
        "user.email=gate@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "chore: seed with overlay",
    )
    _git(repo, "branch", "card/alpha")
    head = _git(repo, "rev-parse", "HEAD")

    board_dir = home / "kanban" / "boards" / "demo"
    board_dir.mkdir(parents=True)
    manifest_bytes = json.dumps(
        {
            "schema_version": 2,
            "board_slug": "demo",
            "repo_root": str(repo),
            "base_ref": "refs/heads/dev",
            "presets": {"verify": {"command": "true", "timeout_seconds": 30}},
        }
    ).encode("utf-8")
    (board_dir / "orchestration.json").write_bytes(manifest_bytes)

    subprocess.run(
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
    config_text = f"state_dir: {state}\nevidence_key_file: {state / 'receipt.key'}\n"
    if allow_overlay:
        config_text += "allow_repo_overlay: true\n"
    (home / "worktree-gate.yaml").write_text(config_text, encoding="utf-8")

    if allow_overlay:
        digest = hashlib.sha256()
        digest.update(b"hermes-gate-manifest-v2\0")
        digest.update(len(manifest_bytes).to_bytes(8, "big"))
        digest.update(manifest_bytes)
        digest.update(len(OVERLAY_BLOB).to_bytes(8, "big"))
        digest.update(OVERLAY_BLOB)
        expected = "sha256:" + digest.hexdigest()
    else:
        expected = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    return home, state, head, expected, manifest_bytes


def _run_gate_and_pr_metadata(
    home: Path, state: Path, head: str, tmp_path: Path
) -> tuple[dict[str, object], dict[str, object], str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "HERMES_PROFILE": "builder",
        "HERMES_KANBAN_TASK": "t-contract",
    }
    verify = subprocess.run(
        [sys.executable, "-m", "worktree_gate.cli", "verify", "verify", "--board", "demo", "--task", "t1"],
        cwd=str(GATE_DIR),
        env=dict(env, PYTHONPATH=str(GATE_DIR)),
        capture_output=True,
        text=True,
    )
    assert verify.returncode == 0, (verify.stdout, verify.stderr)
    assert json.loads(verify.stdout)["commit"] == head
    receipts = sorted((state / "receipts").glob("*.json"))
    assert receipts
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    manifest = receipt["receipt"]["resolvedDependencies"]["manifest"]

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
        env=dict(env, PYTHONPATH=str(INTEGRATE_DIR)),
        capture_output=True,
        text=True,
    )
    assert metadata.returncode == 0, (metadata.stdout, metadata.stderr)
    return json.loads(metadata.stdout), receipt, str(manifest)


def test_overlay_receipt_digest_is_accepted_by_pr_metadata(tmp_path: Path) -> None:
    home, state, head, expected, _ = _overlay_case(tmp_path, allow_overlay=True)
    payload, receipt, manifest = _run_gate_and_pr_metadata(home, state, head, tmp_path)
    assert receipt["receipt"]["externalParameters"]["preset"] == "verify"
    assert manifest == expected
    assert payload["fallback"] is False
    assert payload["presets"] == ["verify"]
    assert "`verify`: exit 0" in payload["body"]


def test_overlay_file_without_allow_setting_keeps_host_only_digest(tmp_path: Path) -> None:
    home, state, head, expected, _ = _overlay_case(tmp_path, allow_overlay=False)
    payload, receipt, manifest = _run_gate_and_pr_metadata(home, state, head, tmp_path)
    assert manifest == expected
    assert payload["fallback"] is False
    assert payload["presets"] == ["verify"]
    assert "`verify`: exit 0" in payload["body"]
