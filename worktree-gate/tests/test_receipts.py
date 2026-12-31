"""Receipt v2 shape, host-shared key semantics, cross-profile collect and review-run."""

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from worktree_gate import cli, evidence
from worktree_gate.errors import ContractError

HEAD = "a" * 40


def _key(tmp_path: Path, name: str = "receipt.key") -> bytes:
    return evidence.validate_key(evidence.keygen(tmp_path / name))


def _v2(
    key: bytes,
    *,
    board: str = "demo",
    task: str = "t1",
    preset: str = "unit",
    commit: str = HEAD,
    tree: str = "b" * 40,
    manifest_digest: str = "sha256:" + "c" * 64,
    exit_code: int = 0,
    timed_out: bool = False,
) -> dict[str, Any]:
    return evidence.build_receipt(
        key=key,
        board=board,
        task=task,
        preset=preset,
        checks=(preset,),
        commit=commit,
        tree=tree,
        manifest_digest=manifest_digest,
        exit_code=exit_code,
        timed_out=timed_out,
        started=1.0,
        ended=2.0,
        runner="builder",
    )


def _publish(directory: Path, receipt: dict[str, Any], key: bytes) -> Path:
    return evidence.write_receipt(directory, receipt, evidence.sign(key, receipt))


def _write_raw(directory: Path, receipt: dict[str, Any], signature: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "raw--receipt.json"
    path.write_text(json.dumps({"receipt": receipt, "signature": signature}), encoding="utf-8")
    return path


def _home(tmp_path: Path) -> tuple[Path, Path, Path]:
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    repo.mkdir()
    return home, state, repo


def _board(home: Path, repo: Path, *, slug: str = "demo", presets: tuple[str, ...] = ("lint", "unit")) -> None:
    board_dir = home / "kanban" / "boards" / slug
    board_dir.mkdir(parents=True)
    (board_dir / "orchestration.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "board_slug": slug,
                "repo_root": str(repo),
                "base_ref": "refs/heads/main",
                "presets": {name: {"command": "true"} for name in presets},
            }
        ),
        encoding="utf-8",
    )


def _env(monkeypatch: pytest.MonkeyPatch, home: Path, state: Path) -> None:
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_GATE_STATE_DIR", str(state))
    for name in (
        "HERMES_EVIDENCE_DIR",
        "HERMES_GATE_EVIDENCE_KEY_FILE",
        "HERMES_REVIEW_EVIDENCE_KEY_FILE",
        "HERMES_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_v2_shape_is_five_keys_and_the_hmac_covers_all_of_them(tmp_path):
    key = _key(tmp_path)
    receipt = _v2(key)
    assert set(evidence.V2_KEYS) == {
        "predicateType",
        "builder",
        "externalParameters",
        "resolvedDependencies",
        "result",
    }
    assert set(receipt) == set(evidence.V2_KEYS)
    assert receipt["predicateType"] == evidence.PREDICATE_TYPE_V2
    assert receipt["builder"]["keyid"] == evidence.keyid(key)
    assert receipt["builder"]["id"] == "hermes-gate/builder"
    assert receipt["externalParameters"]["checks"] == ["unit"]
    assert receipt["resolvedDependencies"]["commit"] == HEAD

    signature = evidence.sign(key, receipt)
    assert evidence.verify(key, receipt, signature)
    assert evidence.check_receipt(receipt, signature, key) == 2

    mutations = {
        "builder": lambda payload: payload["builder"].update(id="hermes-gate/other"),
        "externalParameters": lambda payload: payload["externalParameters"].update(preset="other"),
        "resolvedDependencies": lambda payload: payload["resolvedDependencies"].update(commit="f" * 40),
        "result": lambda payload: payload["result"].update(exitCode=1),
    }
    for name, mutate in mutations.items():
        tampered = copy.deepcopy(receipt)
        mutate(tampered)
        assert not evidence.verify(key, tampered, signature), name
        with pytest.raises(ContractError) as exc:
            evidence.check_receipt(tampered, signature, key)
        assert exc.value.code == "RECEIPT_INVALID", name

    unknown = dict(copy.deepcopy(receipt), predicateType="https://example.invalid/receipt/v3")
    with pytest.raises(ContractError) as exc:
        evidence.check_receipt(unknown, evidence.sign(key, unknown), key)
    assert exc.value.code == "RECEIPT_INVALID"


def test_foreign_key_receipt_is_rejected_with_its_own_code(tmp_path):
    mine = _key(tmp_path, "mine.key")
    other = _key(tmp_path, "other.key")
    assert evidence.keyid(mine) != evidence.keyid(other)
    receipt = _v2(other)
    signature = evidence.sign(other, receipt)

    with pytest.raises(ContractError) as exc:
        evidence.check_receipt(receipt, signature, mine)
    assert exc.value.code == "EVIDENCE_FOREIGN_KEY"
    assert evidence.keyid(other) in exc.value.detail

    forged = copy.deepcopy(receipt)
    forged["builder"]["keyid"] = evidence.keyid(mine)
    with pytest.raises(ContractError) as exc:
        evidence.check_receipt(forged, signature, mine)
    assert exc.value.code == "RECEIPT_INVALID"


def test_v1_receipt_needs_the_documented_legacy_flag(tmp_path):
    key = _key(tmp_path)
    legacy = evidence.build_legacy_receipt(
        board="demo", task="t1", head=HEAD, preset="unit", exit_code=0, started=1.0, ended=2.0, runner="builder"
    )
    signature = evidence.sign(key, legacy)
    assert evidence.receipt_version(legacy) == 1

    with pytest.raises(ContractError) as exc:
        evidence.check_receipt(legacy, signature, key)
    assert exc.value.code == "EVIDENCE_LEGACY"
    assert "--allow-v1-receipt" in exc.value.detail
    assert evidence.check_receipt(legacy, signature, key, allow_legacy=True) == 1


def test_module_documents_the_v2_shape_and_the_legacy_flag(capsys):
    doc = evidence.__doc__ or ""
    for needle in ("predicateType", "builder", "externalParameters", "resolvedDependencies", "--allow-v1-receipt"):
        assert needle in doc, needle
    with pytest.raises(SystemExit):
        cli.main(["collect", "--help"])
    assert "--allow-v1-receipt" in capsys.readouterr().out


def test_collect_finds_receipts_under_two_profile_evidence_dirs(tmp_path, monkeypatch, capsys):
    home, state, _ = _home(tmp_path)
    key_path = evidence.keygen(state / "receipt.key")
    key = evidence.validate_key(key_path)
    dirs = [home / "profiles" / name / "evidence" for name in ("alpha", "beta")]
    for directory in dirs:
        _publish(directory, _v2(key), key)
    _env(monkeypatch, home, state)

    assert cli.main(["collect", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [Path(item["path"]).parent for item in report["verified"]] == dirs
    assert not (state / "receipts").exists(), "the verify-runner directory stays optional"


def test_collect_reports_tamper_and_foreign_key_apart(tmp_path, monkeypatch, capsys):
    home, state, _ = _home(tmp_path)
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    other = _key(tmp_path, "other.key")
    directory = home / "profiles" / "alpha" / "evidence"
    good = _publish(directory, _v2(key), key)
    tampered_path = _publish(directory, _v2(key, preset="lint"), key)
    tampered = json.loads(tampered_path.read_text(encoding="utf-8"))
    tampered["receipt"]["result"]["exitCode"] = 1
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    _publish(directory, _v2(other, preset="extra"), other)
    _env(monkeypatch, home, state)

    assert cli.main(["collect", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [item["path"] for item in report["verified"]] == [str(good)]
    codes = {Path(item["path"]).name: item["code"] for item in report["rejected"]}
    assert codes[tampered_path.name] == "RECEIPT_INVALID"
    assert sorted(codes.values()) == ["EVIDENCE_FOREIGN_KEY", "RECEIPT_INVALID"]


def test_collect_rejects_a_v1_receipt_without_the_legacy_flag(tmp_path, monkeypatch, capsys):
    home, state, _ = _home(tmp_path)
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    legacy = evidence.build_legacy_receipt(
        board="demo", task="t1", head=HEAD, preset="unit", exit_code=0, started=1.0, ended=2.0, runner="builder"
    )
    directory = home / "profiles" / "alpha" / "evidence"
    _write_raw(directory, legacy, evidence.sign(key, legacy))
    _env(monkeypatch, home, state)

    assert cli.main(["collect", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [item["code"] for item in report["rejected"]] == ["EVIDENCE_LEGACY"]
    assert report["verified"] == []

    assert cli.main(["collect", "--json", "--allow-v1-receipt"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [item["preset"] for item in report["verified"]] == ["unit"]
    assert report["rejected"] == []


def test_review_run_is_ready_when_every_preset_has_a_passing_receipt(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo)
    digest = cli._manifest_digest(cli.manifest_path("demo", home))
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    directory = home / "profiles" / "alpha" / "evidence"
    paths = [_publish(directory, _v2(key, preset=name, manifest_digest=digest), key) for name in ("lint", "unit")]
    _env(monkeypatch, home, state)

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "ready"
    assert report["receipts"] == [str(path) for path in paths]
    assert {item["status"] for item in report["presets"]} == {"verified"}

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD]) == 0
    human = capsys.readouterr().out
    assert "decision ready" in human
    assert str(paths[0]) in human


def test_review_run_blocks_and_names_the_missing_preset(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo)
    digest = cli._manifest_digest(cli.manifest_path("demo", home))
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    _publish(home / "profiles" / "alpha" / "evidence", _v2(key, preset="unit", manifest_digest=digest), key)
    _env(monkeypatch, home, state)

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "blocked"
    statuses = {item["preset"]: item["status"] for item in report["presets"]}
    assert statuses == {"lint": "missing", "unit": "verified"}


def test_review_run_blocks_on_a_tampered_receipt(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo, presets=("unit",))
    digest = cli._manifest_digest(cli.manifest_path("demo", home))
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    directory = home / "profiles" / "alpha" / "evidence"
    path = _publish(directory, _v2(key, manifest_digest=digest), key)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["receipt"]["result"]["exitCode"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    _env(monkeypatch, home, state)

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "blocked"
    assert [item["code"] for item in report["rejected"]] == ["RECEIPT_INVALID"]
    assert report["presets"][0]["status"] == "missing"


def test_verify_then_collect_then_review_run_agree_on_one_receipt(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo, presets=("unit",))
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    _env(monkeypatch, home, state)
    head = cli._git_field(repo, "HEAD")
    assert head == ""

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "main.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "c"],
        check=True,
    )
    head = cli._git_field(repo, "HEAD")
    assert len(head) == 40

    assert (
        cli.main(["verify", "unit", "--board", "demo", "--task", "t1", "--repo", str(repo), "--profile", "worker"]) == 0
    )
    summary = json.loads(capsys.readouterr().out)
    stored, signature = evidence.read_receipt(Path(summary["receipt"]))
    assert evidence.check_receipt(stored, signature, key) == 2
    assert stored["resolvedDependencies"]["commit"] == head
    assert stored["builder"]["id"] == "hermes-gate/worker"

    assert cli.main(["collect", "--json", "--board", "demo", "--task", "t1", "--head", head]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [item["path"] for item in report["verified"]] == [summary["receipt"]]

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--repo", str(repo), "--json"]) == 0
    decision = json.loads(capsys.readouterr().out)
    assert decision["decision"] == "ready"
    assert decision["receipts"] == [summary["receipt"]]
    assert decision["commit"] == head


def test_verify_requires_a_profile_before_it_records_a_builder_id(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo)
    evidence.keygen(state / "receipt.key")
    _env(monkeypatch, home, state)

    assert cli.main(["verify", "unit", "--board", "demo", "--task", "t1", "--repo", str(repo)]) == 2
    assert "PROFILE_REQUIRED" in capsys.readouterr().err


def test_collect_handles_malformed_checks_and_non_ascii_keyid_without_crashing(tmp_path, monkeypatch, capsys):
    home, state, _ = _home(tmp_path)
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    directory = home / "profiles" / "alpha" / "evidence"
    bad_checks = _v2(key, preset="unit")
    bad_checks["externalParameters"]["checks"] = 42
    _write_raw(directory, bad_checks, evidence.sign(key, bad_checks))
    foreign = _v2(key, preset="lint")
    foreign["builder"]["keyid"] = "sha256:é"
    (directory / "foreign--receipt.json").write_text(
        json.dumps({"receipt": foreign, "signature": evidence.sign(key, foreign)}),
        encoding="utf-8",
    )
    _env(monkeypatch, home, state)

    assert cli.main(["collect", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["verified"] == []
    assert sorted(item["code"] for item in report["rejected"]) == ["RECEIPT_INVALID", "RECEIPT_INVALID"]


def test_read_receipt_and_write_receipt_reject_non_string_sig_and_traversal(tmp_path):
    key = _key(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"receipt": _v2(key), "signature": None}), encoding="utf-8")
    with pytest.raises(ContractError) as exc:
        evidence.read_receipt(bad)
    assert exc.value.code == "RECEIPT_INVALID"

    evil = _v2(key, task="../escape")
    with pytest.raises(ContractError) as exc:
        evidence.write_receipt(tmp_path / "receipts", evil, evidence.sign(key, evil))
    assert exc.value.code == "TASK_INVALID"


def test_verify_and_review_run_reject_unsafe_task_names_and_dirty_repo(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo, presets=("unit",))
    evidence.keygen(state / "receipt.key")
    _env(monkeypatch, home, state)

    for bad_task in ("../escape", "a/b", ".."):
        assert (
            cli.main(["verify", "unit", "--board", "demo", "--task", bad_task, "--repo", str(repo), "--profile", "w"])
            == 2
        )
        assert "TASK_INVALID" in capsys.readouterr().err
        assert cli.main(["review-run", "--board", "demo", "--task", bad_task, "--head", HEAD]) == 2
        assert "TASK_INVALID" in capsys.readouterr().err

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "main.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "c"],
        check=True,
    )
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    assert cli.main(["verify", "unit", "--board", "demo", "--task", "t1", "--repo", str(repo), "--profile", "w"]) == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err


def test_review_run_blocks_when_newest_matching_receipt_failed(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo, presets=("unit",))
    digest = cli._manifest_digest(cli.manifest_path("demo", home))
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    older = _v2(key, preset="unit", manifest_digest=digest, exit_code=0)
    older["result"]["recordedAt"] = 100.0
    _publish(home / "profiles" / "alpha" / "evidence", older, key)
    newer = _v2(key, preset="unit", manifest_digest=digest, exit_code=1)
    newer["result"]["recordedAt"] = 200.0
    _publish(state / "receipts", newer, key)
    _env(monkeypatch, home, state)

    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--require", "unit", "--json"]) == 1
    )
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "blocked"
    assert report["presets"] == [{"preset": "unit", "status": "failing", "receipt": None}]


def test_review_run_invalidates_receipt_when_overlay_blob_changes(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    overlay = repo / ".hermes" / "presets" / "demo.json"
    overlay.parent.mkdir(parents=True)

    def commit(message: str) -> str:
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=gate",
                "-c",
                "user.email=gate@example.invalid",
                "commit",
                "-qm",
                message,
            ],
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()

    overlay.write_text(json.dumps({"presets": {"lint": {"command": "true"}}}), encoding="utf-8")
    old_head = commit("base overlay")
    _board(home, repo, presets=("unit",))
    (home / "worktree-gate.yaml").write_text("allow_repo_overlay: true\n", encoding="utf-8")
    evidence.validate_key(evidence.keygen(state / "receipt.key"))
    _env(monkeypatch, home, state)

    assert cli.main(["verify", "lint", "--board", "demo", "--task", "t1", "--profile", "builder"]) == 0
    receipt_path = Path(json.loads(capsys.readouterr().out)["receipt"])
    stored, _signature = evidence.read_receipt(receipt_path)
    assert evidence.describe(stored)["preset"] == "lint"

    overlay.write_text(json.dumps({"presets": {"lint": {"command": "false"}}}), encoding="utf-8")
    new_head = commit("change overlay preset")
    assert new_head != old_head

    assert (
        cli.main(
            [
                "review-run",
                "--board",
                "demo",
                "--task",
                "t1",
                "--head",
                old_head,
                "--require",
                "lint",
                "--json",
            ]
        )
        == 1
    )
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "blocked"
    assert report["presets"] == [{"preset": "lint", "status": "missing", "receipt": None}]


def test_review_run_checks_manifest_timed_out_failing_corrupt_require_and_newest(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo, presets=("lint", "unit"))
    digest = cli._manifest_digest(cli.manifest_path("demo", home))
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    alpha = home / "profiles" / "alpha" / "evidence"
    beta = home / "profiles" / "beta" / "evidence"
    _env(monkeypatch, home, state)

    # Mismatched manifest digest is rejected as missing for the current board manifest.
    _publish(alpha, _v2(key, preset="unit", manifest_digest="sha256:" + "0" * 64), key)
    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--require", "unit", "--json"]) == 1
    )
    assert json.loads(capsys.readouterr().out)["presets"] == [{"preset": "unit", "status": "missing", "receipt": None}]

    # Failing verified receipt (non-zero exitCode or timedOut=True with exitCode=0) marks status as failing.
    _publish(alpha, _v2(key, preset="unit", manifest_digest=digest, exit_code=0, timed_out=True), key)
    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--require", "unit", "--json"]) == 1
    )
    assert json.loads(capsys.readouterr().out)["presets"] == [{"preset": "unit", "status": "failing", "receipt": None}]

    # Overwrite alpha with older pass (recordedAt=100) and put newer pass (recordedAt=200) in beta; --require narrows.
    older = _v2(key, preset="unit", manifest_digest=digest)
    older["result"]["recordedAt"] = 100.0
    _publish(alpha, older, key)
    newer = _v2(key, preset="unit", manifest_digest=digest)
    newer["result"]["recordedAt"] = 200.0
    newer_path = _publish(beta, newer, key)
    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--require", "unit", "--json"]) == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "ready"
    assert report["receipts"] == [str(newer_path)]

    # Corrupted JSON named for this board and task blocks review-run.
    corrupt = alpha / "demo--t1--aaaaaaaaaaaa--lint.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert (
        cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--require", "unit", "--json"]) == 1
    )
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["decision"] == "blocked"
    assert [item["path"] for item in blocked["rejected"]] == [str(corrupt)]


def test_check_receipt_rejects_non_hex_signature_and_keyid_as_receipt_invalid(tmp_path):
    key = _key(tmp_path)
    receipt = _v2(key)
    with pytest.raises(ContractError) as signature:
        evidence.check_receipt(receipt, "é" * 64, key)
    assert signature.value.code == "RECEIPT_INVALID"
    bad = _v2(key)
    bad["builder"]["keyid"] = "sha256:é"
    with pytest.raises(ContractError) as keyid:
        evidence.check_receipt(bad, evidence.sign(key, bad), key)
    assert keyid.value.code == "RECEIPT_INVALID"


def test_review_run_honours_skip_names(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo)
    path = cli.manifest_path("demo", home)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["presets"]["lint"]["skip_names"] = ["unit"]
    path.write_text(json.dumps(data), encoding="utf-8")
    digest = cli._manifest_digest(path)
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    _publish(home / "profiles" / "alpha" / "evidence", _v2(key, preset="lint", manifest_digest=digest), key)
    _env(monkeypatch, home, state)

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "ready"
    assert [item["preset"] for item in report["presets"]] == ["lint"]


def test_review_run_fail_fast_stops_on_the_first_failing_preset(tmp_path, monkeypatch, capsys):
    home, state, repo = _home(tmp_path)
    _board(home, repo)
    path = cli.manifest_path("demo", home)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["presets"] = {"a": {"command": "true"}, "b": {"command": "true", "fail_fast": False}, "c": {"command": "true"}}
    path.write_text(json.dumps(data), encoding="utf-8")
    digest = cli._manifest_digest(path)
    key = evidence.validate_key(evidence.keygen(state / "receipt.key"))
    directory = home / "profiles" / "alpha" / "evidence"
    _publish(directory, _v2(key, preset="a", manifest_digest=digest, exit_code=1), key)
    _publish(directory, _v2(key, preset="b", manifest_digest=digest), key)
    _publish(directory, _v2(key, preset="c", manifest_digest=digest), key)
    _env(monkeypatch, home, state)

    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [item["preset"] for item in report["presets"]] == ["a"]
    assert report["presets"][0]["status"] == "failing"

    data["presets"]["a"]["fail_fast"] = False
    path.write_text(json.dumps(data), encoding="utf-8")
    digest = cli._manifest_digest(path)
    _publish(directory, _v2(key, preset="a", manifest_digest=digest, exit_code=1), key)
    _publish(directory, _v2(key, preset="b", manifest_digest=digest), key)
    _publish(directory, _v2(key, preset="c", manifest_digest=digest), key)
    assert cli.main(["review-run", "--board", "demo", "--task", "t1", "--head", HEAD, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [item["preset"] for item in report["presets"]] == ["a", "b", "c"]
    assert [item["status"] for item in report["presets"]] == ["failing", "verified", "verified"]
