import os
import stat
import subprocess

import pytest
from worktree_gate import _platform, evidence
from worktree_gate.errors import ContractError


def test_keygen_is_private_and_never_overwrites(tmp_path):
    path = evidence.keygen(tmp_path / "receipt.key")
    if os.name == "nt":
        assert _platform.key_permissions_ok(path)
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(path.read_bytes()) >= evidence.KEY_MIN_BYTES
    with pytest.raises(ContractError) as exc:
        evidence.keygen(path)
    assert exc.value.code == "RECEIPT_KEY_UNAVAILABLE"
    evidence.keygen(path, force=True)


def test_validate_key_rejects_unsafe_keys(tmp_path):
    loose = tmp_path / "loose.key"
    loose.write_bytes(b"k" * 40)
    if os.name == "nt":
        subprocess.run(["icacls", str(loose), "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True)
    else:
        os.chmod(loose, 0o644)
    with pytest.raises(ContractError):
        evidence.validate_key(loose)

    short = tmp_path / "short.key"
    short.write_bytes(b"k" * 8)
    os.chmod(short, 0o600)
    with pytest.raises(ContractError):
        evidence.validate_key(short)

    real = evidence.keygen(tmp_path / "real.key")
    link = tmp_path / "link.key"
    link.symlink_to(real)
    with pytest.raises(ContractError):
        evidence.validate_key(link)


def test_validate_key_rejects_inside_workspace(tmp_path):
    key = evidence.keygen(tmp_path / "ws" / "receipt.key")
    with pytest.raises(ContractError):
        evidence.validate_key(key, forbidden_roots=(tmp_path / "ws",))


def _receipt(key, *, commit):
    return evidence.build_receipt(
        key=key,
        board="demo",
        task="t1",
        preset="unit",
        checks=("unit",),
        commit=commit,
        tree="b" * 40,
        manifest_digest="sha256:" + "c" * 64,
        exit_code=0,
        timed_out=False,
        started=1.0,
        ended=2.0,
        runner="builder",
    )


def test_sign_and_verify_roundtrip(tmp_path):
    key = evidence.validate_key(evidence.keygen(tmp_path / "receipt.key"))
    receipt = _receipt(key, commit="a" * 40)
    signature = evidence.sign(key, receipt)
    assert evidence.verify(key, receipt, signature)
    tampered = dict(receipt, result=dict(receipt["result"], exitCode=1))
    assert not evidence.verify(key, tampered, signature)


def test_receipt_roundtrip(tmp_path):
    key = evidence.validate_key(evidence.keygen(tmp_path / "receipt.key"))
    receipt = _receipt(key, commit="b" * 40)
    path = evidence.write_receipt(tmp_path / "receipts", receipt, evidence.sign(key, receipt))
    stored, signature = evidence.read_receipt(path)
    assert evidence.verify(key, stored, signature)
