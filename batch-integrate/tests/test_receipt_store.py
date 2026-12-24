"""Receipts are read as evidence, never signed here."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from batch_integrate import config, receipt_store
from batch_integrate.errors import ContractError
from support import canonical, loosen_key, make_key, write_receipt


def test_a_signed_v2_receipt_verifies_and_carries_the_commit_and_preset(tmp_path: Path) -> None:
    key_path = tmp_path / "receipt.key"
    key = make_key(key_path)
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit="a" * 40, preset="verify", checks=["verify", "lint"])

    found = receipt_store.collect([evidence], key=receipt_store.validate_key(key_path))

    assert len(found) == 1
    receipt = found[0]
    assert receipt.version == 2
    assert receipt.verified is True
    assert receipt.error == ""
    assert receipt.commit == "a" * 40
    assert receipt.preset == "verify"
    assert receipt.checks == ("lint", "verify")
    assert receipt.exit_code == 0
    assert receipt.board == "demo"
    assert receipt.task == "t_card"


def test_foreign_key_and_tampered_receipts_are_reported_apart(tmp_path: Path) -> None:
    key = make_key(tmp_path / "receipt.key")
    other = make_key(tmp_path / "other.key")
    evidence = tmp_path / "evidence"
    foreign = write_receipt(evidence, other, commit="b" * 40)
    tampered = write_receipt(evidence, key, commit="c" * 40, preset="lint")
    payload = json.loads(tampered.read_text(encoding="utf-8"))
    payload["receipt"]["result"]["exitCode"] = 1
    tampered.write_text(json.dumps(payload), encoding="utf-8")

    found = {item.path: item for item in receipt_store.collect([evidence], key=key)}

    assert found[foreign].verified is False
    assert found[foreign].error == "EVIDENCE_FOREIGN_KEY"
    assert found[tampered].verified is False
    assert found[tampered].error == "RECEIPT_INVALID"


def test_a_v1_receipt_is_the_pre_receipt_path_not_evidence(tmp_path: Path) -> None:
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    legacy = {
        "board": "demo",
        "task": "t_card",
        "head": "d" * 40,
        "preset": "verify",
        "exit_code": 0,
        "started": 1.0,
        "ended": 2.0,
        "runner": "worker",
        "recorded_at": 3.0,
    }
    signature = hmac.new(key, canonical(legacy), hashlib.sha256).hexdigest()
    (evidence / "legacy.json").write_text(json.dumps({"receipt": legacy, "signature": signature}), encoding="utf-8")

    found = receipt_store.collect([evidence], key=key)

    assert len(found) == 1
    assert found[0].version == 1
    assert found[0].verified is False
    assert found[0].error == "EVIDENCE_LEGACY"


def test_without_a_key_nothing_is_verified(tmp_path: Path) -> None:
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit="e" * 40)

    found = receipt_store.collect([evidence], key=None)

    assert [item.verified for item in found] == [False]
    assert found[0].error == "RECEIPT_KEY_UNAVAILABLE"


def test_a_key_must_be_a_private_regular_file(tmp_path: Path) -> None:
    key_path = tmp_path / "receipt.key"
    make_key(key_path)
    loosen_key(key_path)
    with pytest.raises(ContractError) as loose:
        receipt_store.validate_key(key_path)
    assert loose.value.code == "RECEIPT_KEY_UNAVAILABLE"

    with pytest.raises(ContractError) as absent:
        receipt_store.validate_key(tmp_path / "absent.key")
    assert absent.value.code == "RECEIPT_KEY_UNAVAILABLE"

    short = tmp_path / "short.key"
    short.write_bytes(b"tiny")
    short.chmod(0o600)
    with pytest.raises(ContractError) as tiny:
        receipt_store.validate_key(short)
    assert tiny.value.code == "RECEIPT_KEY_UNAVAILABLE"


def test_validate_key_uses_the_platform_permission_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from batch_integrate import _platform

    key_path = tmp_path / "receipt.key"
    key = make_key(key_path)
    key_path.chmod(0o666)

    class Windowsish:
        key_permission_detail = "key ACL must be private to the current user or cannot be verified"

        def key_permissions_ok(self, path: Path) -> bool:
            return True

    monkeypatch.setattr(_platform, "current", lambda: Windowsish())
    assert receipt_store.validate_key(key_path) == key

    class Unverifiable:
        key_permission_detail = "key ACL cannot be verified"

        def key_permissions_ok(self, path: Path) -> bool:
            return False

    monkeypatch.setattr(_platform, "current", lambda: Unverifiable())
    with pytest.raises(ContractError) as exc:
        receipt_store.validate_key(key_path)
    assert exc.value.code == "RECEIPT_KEY_UNAVAILABLE"
    assert "cannot be verified" in str(exc.value)


def test_evidence_directories_cover_env_profiles_and_the_gate_state(tmp_path: Path) -> None:
    root = tmp_path / "home"
    explicit = tmp_path / "explicit"
    env_dir = tmp_path / "env-evidence"
    profile_dir = root / "profiles" / "alpha" / "evidence"
    state_receipts = tmp_path / "state" / "receipts"
    for directory in (explicit, env_dir, profile_dir, state_receipts):
        directory.mkdir(parents=True)
    settings = config.Settings(state_dir=tmp_path / "state")

    found = receipt_store.evidence_dirs(
        explicit=[explicit],
        env={"HERMES_EVIDENCE_DIR": str(env_dir)},
        root=root,
        settings=settings,
    )

    assert explicit in found
    assert env_dir in found
    assert profile_dir in found
    assert state_receipts in found
    assert len(found) == len(set(found))


def test_the_key_prefers_the_configured_path_then_the_state_dir(tmp_path: Path) -> None:
    configured = tmp_path / "custom.key"
    settings = config.Settings(state_dir=tmp_path / "state", evidence_key_file=str(configured))

    assert receipt_store.key_path(settings) == configured
    assert receipt_store.key_path(config.Settings(state_dir=tmp_path / "state")) == tmp_path / "state" / "receipt.key"


def test_for_commit_keeps_only_passing_receipts_of_that_commit(tmp_path: Path) -> None:
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit="f" * 40, preset="verify")
    write_receipt(evidence, key, commit="f" * 40, preset="lint", exit_code=1)
    write_receipt(evidence, key, commit="0" * 40, preset="verify")
    collected = receipt_store.collect([evidence], key=key)

    picked = receipt_store.for_commit(collected, "f" * 40)

    assert [item.preset for item in picked] == ["verify"]
