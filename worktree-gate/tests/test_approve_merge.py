"""``approve-merge`` TTY attestation over a ``review-run`` receipt.

The receipt shapes here are built with the documented field names on purpose:
``externalParameters.verification_signal`` is what tells a review-run receipt
from a plain ``verify`` receipt, and an approval refuses anything else.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from worktree_gate import cli, evidence

LONG = 12


# --------------------------------------------------------------------------- fixtures


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", "main.txt")
    _git(repo, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "c")
    return repo


def _board(home: Path, repo: Path, *, presets: tuple[str, ...] = ("lint", "unit")) -> Path:
    board_dir = home / "kanban" / "boards" / "demo"
    board_dir.mkdir(parents=True)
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
                "presets": {name: {"command": "true"} for name in presets},
            }
        ),
        encoding="utf-8",
    )
    return path


def _worktree(repo: Path, task: str = "t1") -> Path:
    """The task worktree, created the way ``prepare`` would."""
    path = repo / ".worktrees" / task
    _git(repo, "worktree", "add", "-q", "-b", f"wt/{task}", str(path), "HEAD")
    return path


def _env(monkeypatch: pytest.MonkeyPatch, home: Path, state: Path) -> None:
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_GATE_STATE_DIR", str(state))
    for name in (
        "HERMES_EVIDENCE_DIR",
        "HERMES_GATE_EVIDENCE_KEY_FILE",
        "HERMES_REVIEW_EVIDENCE_KEY_FILE",  # deprecated alias the gate still honours
        "HERMES_PROFILE",
        "HERMES_KANBAN_TASK",
    ):
        monkeypatch.delenv(name, raising=False)


def _key(state: Path) -> bytes:
    path = state / "receipt.key"
    return evidence.validate_key(path if path.is_file() else evidence.keygen(path))


def _receipt(
    key: bytes,
    *,
    commit: str,
    task: str = "t1",
    board: str = "demo",
    preset: str = cli.REVIEW_PRESET,
    signal: str | None = "review-run",
    exit_code: int = 0,
    checks: tuple[str, ...] = ("lint", "unit"),
    manifest_digest: str = "sha256:" + "c" * 64,
) -> dict[str, Any]:
    receipt = evidence.build_receipt(
        key=key,
        board=board,
        task=task,
        preset=preset,
        checks=checks,
        commit=commit,
        tree="b" * 40,
        manifest_digest=manifest_digest,
        exit_code=exit_code,
        timed_out=False,
        started=1.0,
        ended=2.0,
        runner="review-run",
    )
    if signal is not None:
        receipt["externalParameters"]["verification_signal"] = signal
    return receipt


def _publish(directory: Path, receipt: dict[str, Any], key: bytes) -> Path:
    return evidence.write_receipt(directory, receipt, evidence.sign(key, receipt))


class FakeTty:
    """Stands in for the real ``/dev/tty``; it types back whatever it was shown."""

    def __init__(self, answer: str | None = None) -> None:
        self.answer = answer
        self.written: list[str] = []
        self.nonce: str | None = None

    def write(self, text: str) -> None:
        self.written.append(text)
        match = re.search(r"nonce: ([0-9a-f]+)", text)
        if match:
            self.nonce = match.group(1)

    def read_line(self, timeout: float) -> str:
        if self.answer is not None:
            return self.answer
        return self.nonce or ""

    def close(self) -> None:
        pass


def _approve(args: list[str]) -> int:
    return cli.main(["approve-merge", *args])


# ----------------------------------------------------------------- cycle A: approve-merge


def test_approve_merge_refuses_a_verify_receipt(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(state / "receipts", _receipt(key, commit=head, preset="unit", signal="verify"), key)
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    err = capsys.readouterr().err
    assert "RECEIPT_NOT_REVIEW" in err
    assert "verify" in err and "review-run" in err


def test_approve_merge_refuses_a_review_receipt_after_overlay_blob_changes(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    overlay = repo / ".hermes" / "presets" / "demo.json"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(json.dumps({"presets": {"extra": {"command": "true"}}}), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "overlay")
    home, state = tmp_path / "hermes", tmp_path / "state"
    _board(home, repo)
    (home / "worktree-gate.yaml").write_text("allow_repo_overlay: true\n", encoding="utf-8")
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    _env(monkeypatch, home, state)
    loaded = cli.load_board("demo", settings=cli.config.load_settings())
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, checks=("lint", "unit", "extra"), manifest_digest=loaded.digest),
        key,
    )
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 0

    overlay.write_text(json.dumps({"presets": {"extra": {"command": "false"}}}), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "overlay changed")
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    err = capsys.readouterr().err
    assert "RECEIPT_INVALID" in err
    assert "manifest digest" in err


def test_approve_merge_refuses_a_head_that_drifted_from_the_receipt(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    attested = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=attested, manifest_digest=cli._manifest_digest(board_path)),
        key,
    )
    (work / "later.txt").write_text("later\n", encoding="utf-8")
    _git(work, "add", "later.txt")
    _git(work, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "later")
    drifted = _git(work, "rev-parse", "HEAD")
    assert drifted != attested
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    err = capsys.readouterr().err
    assert "HEAD_DRIFT" in err
    assert attested[:LONG] in err and drifted[:LONG] in err


def test_approve_merge_refuses_without_a_tty_before_touching_the_worktree(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(state / "receipts", _receipt(key, commit=head), key)
    _env(monkeypatch, home, state)
    before = sorted(item.name for item in (state / "receipts").iterdir())

    # No faked terminal: pytest's captured stdio is not a TTY, which is exactly
    # the headless-agent case this guard exists for.
    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    err = capsys.readouterr().err
    assert "TTY_REQUIRED" in err
    assert _git(work, "rev-parse", "HEAD") == head
    assert _git(work, "status", "--porcelain") == ""
    assert sorted(item.name for item in (state / "receipts").iterdir()) == before


def test_approve_merge_refuses_inside_a_kanban_task(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(state / "receipts", _receipt(key, commit=head), key)
    _env(monkeypatch, home, state)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_123")
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    assert "OPERATOR_ONLY" in capsys.readouterr().err


def test_approve_merge_attests_with_the_nonce_and_mints_nothing(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, manifest_digest=cli._manifest_digest(board_path)),
        key,
    )
    _env(monkeypatch, home, state)
    tty = FakeTty()
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: tty)
    before = sorted(item.name for item in (state / "receipts").iterdir())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path), "--json"]) == 0
    attestation = json.loads(capsys.readouterr().out)
    assert attestation["board"] == "demo"
    assert attestation["task"] == "t1"
    assert attestation["head"] == head
    assert attestation["receipt"] == str(path)
    assert attestation["nonce_sha256"]
    assert tty.nonce and tty.nonce not in json.dumps(attestation), "the nonce itself is never recorded"
    # An attestation is human input, not a receipt: no receipt is written, and the attestation is persisted.
    assert sorted(item.name for item in (state / "receipts").iterdir()) == before
    persisted = state / "attestations" / "demo" / "t1.json"
    assert json.loads(persisted.read_text(encoding="utf-8")) == attestation


def test_approve_merge_refuses_a_wrong_nonce(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, manifest_digest=cli._manifest_digest(board_path)),
        key,
    )
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty(answer="not-the-nonce"))

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    assert "ATTESTATION_FAILED" in capsys.readouterr().err
    assert not (state / "attestations" / "demo" / "t1.json").exists()


def test_approve_merge_needs_the_legacy_flag_for_a_receipt_without_a_signal(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, signal=None, manifest_digest=cli._manifest_digest(board_path)),
        key,
    )
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())
    base = ["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]

    assert _approve(base) == 2
    err = capsys.readouterr().err
    assert "EVIDENCE_SIGNAL_MISSING" in err
    assert "--allow-legacy-receipt" in err

    assert _approve([*base, "--allow-legacy-receipt"]) == 0
    assert "demo" in capsys.readouterr().out


def test_approve_merge_refuses_a_receipt_for_another_task(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(state / "receipts", _receipt(key, commit=head, task="other"), key)
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    assert "RECEIPT_INVALID" in capsys.readouterr().err


def test_approve_merge_accepts_what_review_run_published(tmp_path, monkeypatch, capsys):
    """The golden path: verify -> review-run -> approve-merge."""
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo, presets=("unit",))
    evidence.keygen(state / "receipt.key")
    key = _key(state)
    _git(repo, "worktree", "add", "-q", "-b", "wt/t1", str(repo / ".worktrees" / "t1"), "HEAD")
    work = repo / ".worktrees" / "t1"
    head = _git(work, "rev-parse", "HEAD")
    _env(monkeypatch, home, state)

    assert cli.main(["verify", "unit", "--board", "demo", "--task", "t1", "--repo", str(work), "--profile", "w"]) == 0
    capsys.readouterr()
    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", head, "--repo", str(work), "--json"]) == 0
    )
    decision = json.loads(capsys.readouterr().out)
    assert decision["decision"] == "ready"
    review_path = Path(decision["review_receipt"])
    stored, signature = evidence.read_receipt(review_path)
    assert evidence.check_receipt(stored, signature, key) == 2
    assert stored["externalParameters"]["verification_signal"] == "review-run"
    assert stored["externalParameters"]["preset"] == cli.REVIEW_PRESET
    assert stored["resolvedDependencies"]["commit"] == head
    assert stored["result"]["exitCode"] == 0

    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())
    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(review_path), "--json"]) == 0
    attestation = json.loads(capsys.readouterr().out)
    assert attestation["head"] == head
    assert attestation["receipt"] == str(review_path)
    persisted = state / "attestations" / "demo" / "t1.json"
    assert json.loads(persisted.read_text(encoding="utf-8")) == attestation


def test_approve_merge_refuses_a_verify_preset_even_with_allow_legacy_receipt(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(
            key,
            commit=head,
            preset="unit",
            signal=None,
            manifest_digest=cli._manifest_digest(board_path),
        ),
        key,
    )
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert (
        _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path), "--allow-legacy-receipt"]) == 2
    )
    assert "RECEIPT_NOT_REVIEW" in capsys.readouterr().err


def test_approve_merge_refuses_a_subset_review_receipt(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo, presets=("lint", "unit"))
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, checks=("lint",), manifest_digest=cli._manifest_digest(board_path)),
        key,
    )
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    err = capsys.readouterr().err
    assert "RECEIPT_INVALID" in err
    assert "unit" in err


def test_approve_merge_refuses_a_stale_manifest_digest(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, manifest_digest="sha256:" + "0" * 64),
        key,
    )
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty())

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    assert "RECEIPT_INVALID" in capsys.readouterr().err


def test_review_run_with_explicit_head_signs_that_commits_tree(tmp_path, monkeypatch, capsys):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    _board(home, repo, presets=("unit",))
    evidence.keygen(state / "receipt.key")
    _git(repo, "worktree", "add", "-q", "-b", "wt/t1", str(repo / ".worktrees" / "t1"), "HEAD")
    work = repo / ".worktrees" / "t1"
    first_head = _git(work, "rev-parse", "HEAD")
    first_tree = _git(work, "rev-parse", f"{first_head}^{{tree}}")
    (work / "extra.txt").write_text("more\n", encoding="utf-8")
    _git(work, "add", "extra.txt")
    _git(work, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "second")
    _env(monkeypatch, home, state)

    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", first_head, "--repo", str(work), "--json"])
        == 1
    )
    decision = json.loads(capsys.readouterr().out)
    stored, _ = evidence.read_receipt(Path(decision["review_receipt"]))
    assert stored["resolvedDependencies"]["commit"] == first_head
    assert stored["resolvedDependencies"]["tree"] == first_tree


@pytest.mark.parametrize(
    "answer",
    ["nonce-é", pytest.param("\ud83d\ude00", id="lone-surrogates-from-windows-getwch")],
)
def test_approve_merge_refuses_a_non_ascii_nonce_without_a_traceback(tmp_path, monkeypatch, capsys, answer):
    home, state = tmp_path / "hermes", tmp_path / "state"
    repo = _repo(tmp_path)
    board_path = _board(home, repo)
    key = _key(state)
    work = _worktree(repo)
    head = _git(work, "rev-parse", "HEAD")
    path = _publish(
        state / "receipts",
        _receipt(key, commit=head, manifest_digest=cli._manifest_digest(board_path)),
        key,
    )
    _env(monkeypatch, home, state)
    monkeypatch.setattr(cli, "open_attestation_tty", lambda: FakeTty(answer=answer))

    assert _approve(["t1", "--board", "demo", "--repo", str(repo), "--receipt", str(path)]) == 2
    err = capsys.readouterr().err
    assert "ATTESTATION_FAILED" in err
    assert "Traceback" not in err
    assert not (state / "attestations" / "demo" / "t1.json").exists()
