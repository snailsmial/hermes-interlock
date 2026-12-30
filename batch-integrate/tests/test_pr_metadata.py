"""PR metadata is derived from commits plus verified receipts - nothing typed by hand."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from batch_integrate import config, pr_metadata, receipt_store
from batch_integrate import manifest as board_manifest
from batch_integrate.errors import ContractError
from support import add_origin, evidence_material, git, make_branch, make_key, make_repo, write_board, write_receipt

SECTIONS = ("## Summary", "## Evidence", "## Merge Danger")


def _board_and_repo(tmp_path: Path) -> tuple[board_manifest.BoardManifest, Path]:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/alpha", {"shared.txt": "alpha\n", "alpha.txt": "a\n"}, message="feat(alpha): add alpha")
    make_branch(repo, "card/beta", {"shared.txt": "beta\n", "beta.txt": "b\n"}, message="fix(beta): correct beta")
    path = write_board(
        tmp_path / "home",
        repo,
        presets={"verify": {"command": "true"}, "lint": {"command": "true"}},
        pr_metadata={"labels": ["ai-bot", "integrate"]},
    )
    return board_manifest.load(path), repo


def _head(repo: Path, branch: str = "card/alpha") -> str:
    return git(repo, "rev-parse", branch).stdout.strip()


def _settings(tmp_path: Path) -> config.Settings:
    return config.Settings(state_dir=tmp_path / "state", title_max_length=100)


def test_metadata_with_receipts_names_the_commit_the_presets_and_the_exit_code(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    material = evidence_material(board.path, repo, head)
    write_receipt(evidence, key, commit=head, preset="verify", **material)
    write_receipt(evidence, key, commit=head, preset="lint", checks=["lint", "fmt"], **material)
    chain = receipt_store.for_commit(receipt_store.collect([evidence], key=key), head)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha", "card/beta"),
        chain=chain,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is False
    assert meta.commit == head
    assert meta.presets == ("lint", "verify")
    assert meta.receipts == (
        f"demo--t_card--{head[:12]}--lint.json",
        f"demo--t_card--{head[:12]}--verify.json",
    )
    for section in SECTIONS:
        assert section in meta.body
    assert head[:12] in meta.body
    assert "`verify`: exit 0" in meta.body
    assert "`lint`: exit 0" in meta.body
    assert "Fallback" not in meta.body
    assert meta.title.startswith(("feat(alpha):", "fix(beta):"))
    assert len(meta.title) <= 100
    assert meta.base_ref == "refs/heads/main"
    assert meta.labels == ("ai-bot", "integrate")


def test_a_body_without_receipts_is_labeled_as_the_fallback_path(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=(),
        settings=_settings(tmp_path),
    )

    assert meta.fallback is True
    assert meta.presets == ()
    assert meta.receipts == ()
    assert "Fallback (pre-receipt path)" in meta.body
    assert "no preset, command, or exit code is claimed" in meta.body
    for section in SECTIONS:
        assert section in meta.body


def test_receipts_for_another_commit_are_ignored(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit="9" * 40)
    collected = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=collected,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is True
    assert "Fallback (pre-receipt path)" in meta.body


def test_unverified_and_legacy_receipts_are_counted_not_trusted(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    other = make_key(tmp_path / "other.key")
    evidence = tmp_path / "evidence"
    material = evidence_material(board.path, repo, head)
    write_receipt(evidence, key, commit=head, preset="verify", **material)
    write_receipt(evidence, other, commit=head, preset="lint", **material)
    collected = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=collected,
        settings=_settings(tmp_path),
    )

    assert meta.presets == ("verify",)
    assert meta.fallback is False
    assert "1 receipt was present but did not verify" in meta.body
    assert "EVIDENCE_FOREIGN_KEY" in meta.body


def test_the_merge_danger_section_names_shared_files_and_the_target(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha", "card/beta"),
        chain=(),
        settings=_settings(tmp_path),
    )

    assert "Target: `refs/heads/main`" in meta.body
    assert "`card/alpha`" in meta.body and "`card/beta`" in meta.body
    assert "shared.txt" in meta.body


def test_title_is_truncated_to_the_configured_limit(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)

    title = pr_metadata.derive_title(board, head=head, limit=12)

    assert len(title) <= 12
    assert title.strip() == title


def test_failing_and_foreign_board_receipts_never_produce_verified_evidence(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    material = evidence_material(board.path, repo, head)
    write_receipt(evidence, key, commit=head, board="demo", preset="verify", exit_code=1, **material)
    write_receipt(evidence, key, commit=head, board="other-board", preset="lint", exit_code=0, **material)
    collected = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=collected,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is True
    assert meta.presets == ()
    assert meta.receipts == ()
    assert meta.failures == (("verify", 1),)
    assert "Fallback (pre-receipt path)" in meta.body
    assert "`verify`: failed with exit 1" in meta.body
    assert "did not verify" not in meta.body
    assert "EVIDENCE_NONZERO_EXIT" in meta.body


def test_open_pull_request_passes_head_strips_refs_heads_and_raises_on_gh_failure(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    add_origin(repo, tmp_path / "remote", "card/alpha")
    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=(),
        settings=_settings(tmp_path),
    )
    recorded: list[list[str]] = []

    def ok_runner(args: list[str], **_kwargs: object) -> SimpleNamespace:
        recorded.append(args)
        return SimpleNamespace(returncode=0, stdout="https://github.com/org/repo/pull/1\n", stderr="")

    pr_metadata.open_pull_request(meta, draft=True, head_ref="card/alpha", repo_root=repo, runner=ok_runner)
    assert "--base" in recorded[0] and recorded[0][recorded[0].index("--base") + 1] == "main"
    assert "--head" in recorded[0] and recorded[0][recorded[0].index("--head") + 1] == "card/alpha"

    def fail_runner(_args: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stdout="", stderr="not authenticated")

    with pytest.raises(ContractError) as exc:
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=fail_runner)
    assert exc.value.code == "GH_FAILED"
    assert "not authenticated" in exc.value.detail

    def missing_runner(_args: list[str], **_kwargs: object) -> SimpleNamespace:
        raise FileNotFoundError("gh")

    with pytest.raises(ContractError) as missing:
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=missing_runner)
    assert missing.value.code == "GH_FAILED"


def test_open_pull_request_refuses_without_a_head_branch_at_the_attested_commit(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    meta = pr_metadata.build(board, head=head, branches=("card/alpha",), chain=(), settings=_settings(tmp_path))

    def never_called(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise AssertionError("gh must not run without a verified head branch")

    with pytest.raises(ContractError) as missing:
        pr_metadata.open_pull_request(meta, repo_root=repo, runner=never_called)
    assert missing.value.code == "HEAD_DRIFT"
    with pytest.raises(ContractError) as wrong:
        pr_metadata.open_pull_request(meta, head_ref="card/beta", repo_root=repo, runner=never_called)
    assert wrong.value.code == "HEAD_DRIFT"


@pytest.mark.parametrize("legacy_encoding", [False, True])
def test_unicode_git_output_metadata_preserves_commit_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_encoding: bool
) -> None:
    repo = make_repo(tmp_path / "repo")
    subject = "feat: thêm 日本語 “x”"
    head = make_branch(repo, "card/unicode", {"unicode.txt": "fixture"}, message=subject)
    path = write_board(tmp_path / "home", repo, presets={"verify": {"command": "true"}})
    board = board_manifest.load(path)
    if legacy_encoding:
        # platform: emulate the Windows ANSI subprocess default on every CI OS.
        monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/unicode",),
        chain=(),
        settings=_settings(tmp_path),
    )
    assert meta.title == subject
    assert subject in meta.body

    def local_gh(_args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write('Góp ý 日本語'.encode('utf-8'))"],
            **kwargs,
        )

    add_origin(repo, tmp_path / "remote", "card/unicode")
    result = pr_metadata.open_pull_request(meta, head_ref="card/unicode", repo_root=repo, runner=local_gh)
    assert result.stdout == "Góp ý 日本語"


def test_unicode_git_output_overrides_legacy_log_encoding(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    subject = "feat: café"
    head = make_branch(repo, "card/unicode", {"unicode.txt": "fixture"}, message=subject)
    git(repo, "config", "i18n.logOutputEncoding", "ISO-8859-1")
    path = write_board(tmp_path / "home", repo, presets={"verify": {"command": "true"}})
    board = board_manifest.load(path)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/unicode",),
        chain=(),
        settings=_settings(tmp_path),
    )
    assert meta.title == subject
    assert subject in meta.body
    assert git(repo, "config", "i18n.logOutputEncoding").stdout.strip() == "ISO-8859-1"


def test_unicode_git_output_legacy_commit_without_encoding_fails_closed(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    parent = _head(repo, "main")
    tree = git(repo, "rev-parse", f"{parent}^{{tree}}").stdout.strip()
    raw = (
        f"tree {tree}\nparent {parent}\nauthor Test <test@example.invalid> 1700000000 +0000\n"
        "committer Test <test@example.invalid> 1700000000 +0000\n\n"
    ).encode("ascii") + b"feat: caf\xe9\n"
    created = (
        subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=raw,
            capture_output=True,
            check=True,
        )
        .stdout.decode("ascii")
        .strip()
    )
    with pytest.raises(ContractError) as exc:
        pr_metadata.derive_title(board, head=created)
    assert exc.value.code == "GIT_FAILED"
    assert "UTF-8" in exc.value.detail


@pytest.mark.parametrize("exit_code", [0, 1])
def test_unicode_git_output_gh_diagnostics_are_lossy(tmp_path: Path, exit_code: int) -> None:
    board, repo = _board_and_repo(tmp_path)
    meta = pr_metadata.build(board, head=_head(repo), branches=("card/alpha",), chain=(), settings=_settings(tmp_path))
    add_origin(repo, tmp_path / "remote", "card/alpha")
    calls = []

    def local_gh(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(args)
        return subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'url\\xe9'); "
                f"sys.stderr.buffer.write(b'err\\xe9'); sys.exit({exit_code})",
            ],
            **kwargs,
        )

    if exit_code:
        with pytest.raises(ContractError) as exc:
            pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=local_gh)
        assert exc.value.code == "GH_FAILED"
        assert exc.value.detail == "err\ufffd"
    else:
        result = pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=local_gh)
        assert result.stdout == "url\ufffd"
        assert result.stderr == "err\ufffd"
    assert len(calls) == 1


def test_receipts_with_a_stale_manifest_or_tree_are_reported_and_never_cited(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    material = evidence_material(board.path, repo, head)
    write_receipt(
        evidence,
        key,
        commit=head,
        preset="verify",
        tree=material["tree"],
        manifest="sha256:" + "a" * 64,
    )
    write_receipt(
        evidence,
        key,
        commit=head,
        preset="lint",
        tree="1" * 40,
        manifest=material["manifest"],
    )
    collected = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=collected,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is True
    assert meta.presets == ()
    assert meta.receipts == ()
    assert "EVIDENCE_MANIFEST_MISMATCH" in meta.body
    assert "EVIDENCE_TREE_MISMATCH" in meta.body
    assert "did not verify" in meta.body


def test_a_signed_failure_is_listed_apart_from_passes_and_not_claimed_as_absent(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    material = evidence_material(board.path, repo, head)
    write_receipt(evidence, key, commit=head, preset="lint", exit_code=0, **material)
    write_receipt(evidence, key, commit=head, preset="verify", exit_code=7, **material)
    collected = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=collected,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is False
    assert meta.presets == ("lint",)
    assert meta.failures == (("verify", 7),)
    assert "`lint`: exit 0" in meta.body
    assert "`verify`: failed with exit 7" in meta.body
    assert "did not verify" not in meta.body
    assert "Presets covered: `lint`." in meta.body


def test_a_newer_signed_failure_overrides_an_earlier_pass_for_the_same_task(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    material = evidence_material(board.path, repo, head)
    passed = tmp_path / "evidence-pass"
    failed = tmp_path / "evidence-fail"
    write_receipt(passed, key, commit=head, task="t_card", preset="verify", recorded_at=1.0, **material)
    write_receipt(
        failed,
        key,
        commit=head,
        task="t_card",
        preset="verify",
        exit_code=7,
        recorded_at=2.0,
        **material,
    )
    chain = receipt_store.collect([passed, failed], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=chain,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is True
    assert meta.presets == ()
    assert meta.receipts == ()
    assert meta.failures == (("verify", 7),)
    assert "`verify`: failed with exit 7" in meta.body
    assert "`verify`: exit 0" not in meta.body

    def never_called(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise AssertionError("gh must not run when a signed receipt reports a failing preset")

    with pytest.raises(ContractError) as exc:
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=never_called)
    assert exc.value.code == "EVIDENCE_FAILING"


def test_a_newer_pass_supersedes_an_earlier_failure_for_the_same_task(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    material = evidence_material(board.path, repo, head)
    failed = tmp_path / "evidence-fail"
    passed = tmp_path / "evidence-pass"
    write_receipt(
        failed,
        key,
        commit=head,
        task="t_card",
        preset="verify",
        exit_code=7,
        recorded_at=1.0,
        **material,
    )
    write_receipt(passed, key, commit=head, task="t_card", preset="verify", recorded_at=2.0, **material)
    chain = receipt_store.collect([failed, passed], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=chain,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is False
    assert meta.presets == ("verify",)
    assert meta.receipts == (f"demo--t_card--{head[:12]}--verify.json",)
    assert meta.failures == ()
    assert "`verify`: exit 0" in meta.body
    assert "failed with exit" not in meta.body


def test_one_tasks_pass_does_not_hide_another_tasks_failure(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    material = evidence_material(board.path, repo, head)
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit=head, task="t_alpha", preset="verify", recorded_at=2.0, **material)
    write_receipt(
        evidence,
        key,
        commit=head,
        task="t_beta",
        preset="verify",
        exit_code=7,
        recorded_at=1.0,
        **material,
    )
    chain = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha", "card/beta"),
        chain=chain,
        settings=_settings(tmp_path),
    )

    assert meta.presets == ("verify",)
    assert meta.receipts == (f"demo--t_alpha--{head[:12]}--verify.json",)
    assert meta.failures == (("verify", 7),)
    assert "`verify`: exit 0" in meta.body
    assert "`verify`: failed with exit 7" in meta.body


def test_receipts_for_removed_presets_and_internal_review_are_excluded(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    material = evidence_material(board.path, repo, head)
    write_receipt(evidence, key, commit=head, preset="old-preset", **material)
    write_receipt(evidence, key, commit=head, preset="_review", **material)
    collected = receipt_store.collect([evidence], key=key)

    meta = pr_metadata.build(
        board,
        head=head,
        branches=("card/alpha",),
        chain=collected,
        settings=_settings(tmp_path),
    )

    assert meta.fallback is True
    assert meta.presets == ()
    assert meta.receipts == ()
    assert "EVIDENCE_PRESET_UNKNOWN" in meta.body
    assert "`_review`" not in meta.body
    assert "old-preset" not in meta.presets


def test_open_pr_refuses_to_attest_a_signed_failing_receipt(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    key = make_key(tmp_path / "receipt.key")
    evidence = tmp_path / "evidence"
    write_receipt(evidence, key, commit=head, preset="verify", exit_code=7, **evidence_material(board.path, repo, head))
    collected = receipt_store.collect([evidence], key=key)
    meta = pr_metadata.build(board, head=head, branches=("card/alpha",), chain=collected, settings=_settings(tmp_path))

    def never_called(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise AssertionError("gh must not run when a signed receipt reports a failing preset")

    with pytest.raises(ContractError) as exc:
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=never_called)
    assert exc.value.code == "EVIDENCE_FAILING"


def test_open_pr_refuses_an_unpushed_or_outdated_remote_branch_without_calling_gh(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    meta = pr_metadata.build(board, head=head, branches=("card/alpha",), chain=(), settings=_settings(tmp_path))
    add_origin(repo, tmp_path / "remote")

    def never_called(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise AssertionError("gh must not run when origin does not hold the attested commit")

    with pytest.raises(ContractError) as unpushed:
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=never_called)
    assert unpushed.value.code == "HEAD_DRIFT"
    assert "origin/card/alpha" in unpushed.value.detail

    git(repo, "push", "-q", "origin", "refs/heads/main:refs/heads/card/alpha")
    with pytest.raises(ContractError) as outdated:
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=never_called)
    assert outdated.value.code == "HEAD_DRIFT"
    assert "origin/card/alpha" in outdated.value.detail


def test_open_pr_passes_a_plain_branch_name_for_a_remote_base_ref(tmp_path: Path) -> None:
    board, repo = _board_and_repo(tmp_path)
    head = _head(repo)
    add_origin(repo, tmp_path / "remote", "card/alpha")
    base_meta = pr_metadata.build(board, head=head, branches=("card/alpha",), chain=(), settings=_settings(tmp_path))
    recorded: list[list[str]] = []

    def ok_runner(args: list[str], **_kwargs: object) -> SimpleNamespace:
        recorded.append(args)
        return SimpleNamespace(returncode=0, stdout="https://example.invalid/pr/1\n", stderr="")

    for ref, expected in (
        ("refs/remotes/origin/main", "main"),
        ("refs/remotes/origin/feature/x", "feature/x"),
        ("refs/heads/release", "release"),
    ):
        meta = replace(base_meta, base_ref=ref)
        pr_metadata.open_pull_request(meta, head_ref="card/alpha", repo_root=repo, runner=ok_runner)
        args = recorded[-1]
        assert args[args.index("--base") + 1] == expected
