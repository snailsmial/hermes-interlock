"""GH #48/#49: shared gate settings, preset options, manifest checks and diagnostics."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from batch_integrate import cli, config, manifest, runner
from batch_integrate.errors import ContractError
from support import git, make_branch, make_repo, write_board


def _settings(tmp_path: Path, **kwargs: object) -> config.Settings:
    defaults: dict[str, object] = {"state_dir": tmp_path / "state", "tmp_worktree_root": str(tmp_path / "tmp")}
    defaults.update(kwargs)
    return config.Settings(**defaults)  # type: ignore[arg-type]


def _board(tmp_path: Path, repo: Path, **kwargs: object) -> manifest.BoardManifest:
    path = write_board(tmp_path / "home", repo, **kwargs)
    return manifest.load(path)


def _yaml(root: Path, name: str, text: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_text(text, encoding="utf-8")
    return path


class _RecordingPlatform:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def supervise(self, command: str, **kwargs: object) -> tuple[int, bool]:
        self.calls.append((command, kwargs))
        return 0, False

    def lock_exclusive(self, fd: int, **kwargs: object) -> None:
        return None

    def write_lock_owner(self, fd: int, text: str) -> None:
        return None

    def unlock(self, fd: int) -> None:
        return None


# --- shared settings (#48) -------------------------------------------------


def test_gate_yaml_state_dir_key_file_and_preset_knobs_feed_batch_integrate(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _yaml(
        root,
        "worktree-gate.yaml",
        "\n".join(
            [
                f"state_dir: {tmp_path / 'gate-state'}",
                f"evidence_key_file: {tmp_path / 'gate.key'}",
                "extra_safe_env:",
                "  - EXTRA_FLAG",
                "cmd_timeout_seconds: 42",
                "allow_repo_overlay: true",
                "lock_timeout_seconds: 7",
            ]
        )
        + "\n",
    )

    settings = config.load_settings(env={"HERMES_HOME": str(root)}, root=root)

    assert settings.state_dir == tmp_path / "gate-state"
    assert settings.evidence_key_file == str(tmp_path / "gate.key")
    assert settings.extra_safe_env == ("EXTRA_FLAG",)
    assert settings.cmd_timeout_seconds == 42
    assert settings.allow_repo_overlay is True
    assert settings.lock_timeout_seconds == 7


def test_env_overrides_gate_yaml_and_batch_yaml_state_dir_remains_a_fallback(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _yaml(root, "batch-integrate.yaml", f"state_dir: {tmp_path / 'batch-state'}\n")
    _yaml(root, "worktree-gate.yaml", "cmd_timeout_seconds: 5\n")

    from_batch = config.load_settings(env={"HERMES_HOME": str(root)}, root=root)
    assert from_batch.state_dir == tmp_path / "batch-state"

    _yaml(
        root,
        "worktree-gate.yaml",
        f"state_dir: {tmp_path / 'gate-state'}\nevidence_key_file: {tmp_path / 'gate.key'}\n",
    )
    from_gate = config.load_settings(
        env={
            "HERMES_HOME": str(root),
            "HERMES_GATE_STATE_DIR": str(tmp_path / "env-state"),
            "HERMES_GATE_EVIDENCE_KEY_FILE": str(tmp_path / "env.key"),
        },
        root=root,
    )
    assert from_gate.state_dir == tmp_path / "env-state"
    assert from_gate.evidence_key_file == str(tmp_path / "env.key")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("batch-integrate.yaml", "default_pr_label: [unclosed\n"),
        ("batch-integrate.yaml", "title_max_length: abc\n"),
        ("batch-integrate.yaml", "default_pr_label: [a, b]\n"),
        ("worktree-gate.yaml", "state_dir: [unclosed\n"),
        ("worktree-gate.yaml", "cmd_timeout_seconds: nope\n"),
        ("worktree-gate.yaml", "extra_safe_env: EXTRA\n"),
        ("worktree-gate.yaml", "allow_repo_overlay: maybe\n"),
    ],
)
def test_malformed_or_mistyped_shared_config_is_a_contract_error(tmp_path: Path, name: str, text: str) -> None:
    root = tmp_path / "hermes"
    _yaml(root, name, text)

    with pytest.raises(ContractError) as exc:
        config.load_settings(env={"HERMES_HOME": str(root)}, root=root)

    assert exc.value.code == "CONFIG_INVALID"


# --- manifest/preset/overlay settings (#48/#49) ---------------------------


def test_manifest_validates_pr_metadata_types_base_ref_and_board_slug(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    root = tmp_path / "home"

    bad_meta = write_board(root, repo, pr_metadata={"labels": 5})
    with pytest.raises(ContractError) as labels:
        manifest.load(bad_meta)
    assert labels.value.code == "MANIFEST_INVALID"

    bad_sections = write_board(root, repo, pr_metadata={"required_sections": "Summary"})
    with pytest.raises(ContractError) as sections:
        manifest.load(bad_sections)
    assert sections.value.code == "MANIFEST_INVALID"

    bad_limit = write_board(root, repo, pr_metadata={"title_max_length": "abc"})
    with pytest.raises(ContractError) as limit:
        manifest.load(bad_limit)
    assert limit.value.code == "MANIFEST_INVALID"

    bad_base = write_board(root, repo, base_ref="main")
    with pytest.raises(ContractError) as base_ref:
        manifest.load(bad_base)
    assert base_ref.value.code == "MANIFEST_INVALID"

    mismatch = write_board(root, repo, slug="demo")
    raw = json.loads(mismatch.read_text(encoding="utf-8"))
    raw["board_slug"] = "other"
    mismatch.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ContractError) as slug:
        manifest.load_board("demo", root=root)
    assert slug.value.code == "MANIFEST_INVALID"

    with pytest.raises(ContractError) as directory:
        manifest.load(tmp_path)
    assert directory.value.code == "MANIFEST_INVALID"


def test_preset_options_and_repo_overlay_are_honoured_or_rejected(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    root = tmp_path / "home"
    path = write_board(
        root,
        repo,
        presets={
            "audit": {"command": "echo audit"},
            "verify": {
                "command": "true",
                "workdir": "sub",
                "timeout_seconds": 30,
                "env_by_profile": {"builder": ["PROFILE_FLAG"]},
                "cleanup_hooks": ["true"],
                "lock_free": True,
                "skip_names": ["audit"],
                "fail_fast": False,
                "max_attempts": 2,
            },
        },
    )

    board = manifest.load(path)
    preset = board.presets["verify"]
    assert preset.workdir == "sub"
    assert preset.timeout_seconds == 30
    assert preset.env_by_profile == {"builder": ("PROFILE_FLAG",)}
    assert preset.cleanup_hooks == ("true",)
    assert preset.lock_free is True
    assert preset.skip_names == ("audit",)
    assert preset.fail_fast is False
    assert preset.max_attempts == 2
    assert preset.source == "board"

    overlay = manifest.load(path, overlay={"presets": {"lint": {"command": "echo lint"}}})
    assert overlay.presets["lint"].source == "overlay"
    assert overlay.presets["lint"].command == "echo lint"

    with pytest.raises(ContractError) as duplicate:
        manifest.load(path, overlay={"presets": {"verify": {"command": "false"}}})
    assert duplicate.value.code == "PRESET_CONFLICT"

    with pytest.raises(ContractError) as forbidden:
        manifest.load(path, overlay={"presets": {"lint": {"command": "true", "env_by_profile": {"builder": ["X"]}}}})
    assert forbidden.value.code == "OVERLAY_FORBIDDEN"

    with pytest.raises(ContractError) as unknown:
        manifest.load(path, overlay={"presets": {"lint": {"command": "true", "bogus": 1}}})
    assert unknown.value.code == "MANIFEST_UNKNOWN_KEY"

    bad_host = write_board(root, repo, presets={"verify": {"command": "true", "bogus": 1}})
    with pytest.raises(ContractError) as host_unknown:
        manifest.load(bad_host)
    assert host_unknown.value.code == "MANIFEST_UNKNOWN_KEY"


def test_repo_overlay_is_read_only_when_the_host_allows_it(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    root = tmp_path / "home"
    overlay = json.dumps({"presets": {"lint": {"command": "test -f main.txt", "workdir": "."}}})
    make_branch(repo, "main-with-overlay", {".hermes/presets/demo.json": overlay}, base="main")
    # Move main forward to the overlay commit so base_ref resolves to it.
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--ff-only", "-q", "main-with-overlay")
    write_board(root, repo, slug="demo")

    disallowed = manifest.load_board("demo", root=root, settings=config.Settings(allow_repo_overlay=False))
    assert sorted(disallowed.presets) == ["verify"]

    allowed = manifest.load_board("demo", root=root, settings=config.Settings(allow_repo_overlay=True))
    assert sorted(allowed.presets) == ["lint", "verify"]
    assert allowed.presets["lint"].source == "overlay"


# --- runner preset options and diagnostics (#48/#49) -----------------------


def test_runner_passes_env_by_profile_extra_safe_env_timeout_and_runs_cleanup_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/opts", {"opts.txt": "ok\n"})
    board = _board(
        tmp_path,
        repo,
        presets={
            "verify": {
                "command": "custom-preset --flag",
                "env_by_profile": {"builder": ["PROFILE_FLAG"]},
                "cleanup_hooks": ["echo cleaned"],
                "fail_fast": False,
                "max_attempts": 2,
            }
        },
    )
    settings = _settings(
        tmp_path,
        extra_safe_env=("EXTRA_FLAG",),
        cmd_timeout_seconds=42,
        lock_timeout_seconds=5,
    )
    fake = _RecordingPlatform()
    monkeypatch.setattr(runner._platform, "current", lambda: fake)

    result = runner.integrate(
        board,
        ["card/opts"],
        "verify",
        settings=settings,
        env={
            "PATH": "/usr/bin:/bin",
            "HERMES_PROFILE": "builder",
            "PROFILE_FLAG": "p",
            "EXTRA_FLAG": "e",
            "UNSAFE_FLAG": "no",
        },
    )

    assert result.exit_code == 0
    assert len(fake.calls) == 2
    command, kwargs = fake.calls[0]
    assert command == "custom-preset --flag"
    assert kwargs["timeout"] == 42
    env = kwargs["env"]
    assert env["PROFILE_FLAG"] == "p"
    assert env["EXTRA_FLAG"] == "e"
    assert env["HERMES_PROFILE"] == "builder"
    assert "UNSAFE_FLAG" not in env
    assert fake.calls[1][0] == "echo cleaned"
    assert (settings.state_dir / "verify.lock").exists()
    assert (settings.state_dir / "locks" / "verify.lock").exists()


def test_profile_env_mapping_without_a_profile_is_a_named_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/profile", {"profile.txt": "ok\n"})
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "true", "env_by_profile": {"builder": ["PROFILE_FLAG"]}}},
    )
    settings = _settings(tmp_path)
    fake = _RecordingPlatform()
    monkeypatch.setattr(runner._platform, "current", lambda: fake)

    with pytest.raises(ContractError) as exc:
        runner.integrate(board, ["card/profile"], "verify", settings=settings, env={"PATH": "/usr/bin:/bin"})

    assert exc.value.code == "PROFILE_REQUIRED"
    assert fake.calls == []
    assert not any((tmp_path / "tmp").glob("hermes-integrate-*"))


def test_cleanup_hooks_run_in_the_worktree_and_a_failing_hook_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/hook", {"hook.txt": "ok\n"})
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "true", "cleanup_hooks": ["printf cleaned > cleaned.txt"]}},
    )
    settings = _settings(tmp_path)

    kept = runner.integrate(board, ["card/hook"], "verify", settings=settings, keep=True)

    worktree = Path(kept.temp_dir) / "worktree"
    assert (worktree / "cleaned.txt").read_text(encoding="utf-8") == "cleaned"
    assert kept.cleanup == ()
    git(repo, "worktree", "remove", "--force", str(worktree))

    failing = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "true", "cleanup_hooks": ["exit 9"]}},
    )
    result = runner.integrate(failing, ["card/hook"], "verify", settings=settings)
    assert result.exit_code == 0
    assert result.cleanup == ("cleanup_hooks[0] exited 9",)
    assert result.cleaned is True


def test_missing_workdir_is_named_before_platform_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/workdir", {"workdir.txt": "ok\n"})
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "true", "workdir": "does-not-exist"}},
    )
    settings = _settings(tmp_path)

    class NoShell(_RecordingPlatform):
        def supervise(self, command: str, **kwargs: object) -> tuple[int, bool]:
            raise ContractError("POSIX_SHELL_MISSING", "no POSIX shell found")

    monkeypatch.setattr(runner._platform, "current", lambda: NoShell())

    with pytest.raises(ContractError) as exc:
        runner.integrate(board, ["card/workdir"], "verify", settings=settings)
    assert exc.value.code == "WORKDIR_MISSING"
    assert "POSIX_SHELL_MISSING" not in str(exc.value)


def test_unrelated_histories_report_merge_failed_and_the_preset_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    git(repo, "checkout", "-q", "--orphan", "card/orphan")
    git(repo, "rm", "-q", "-f", "main.txt")
    (repo / "unrelated.txt").write_text("other\n", encoding="utf-8")
    git(repo, "add", "unrelated.txt")
    git(repo, "commit", "-qm", "feat: unrelated root")
    git(repo, "checkout", "-q", "main")
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "touch preset-ran.txt"}},
    )
    settings = _settings(tmp_path)
    fake = _RecordingPlatform()
    monkeypatch.setattr(runner._platform, "current", lambda: fake)

    result = runner.integrate(board, ["card/orphan"], "verify", settings=settings, keep=True)

    assert result.error == "MERGE_FAILED"
    assert result.error != "MERGE_CONFLICT"
    assert result.conflict_paths == ()
    assert fake.calls == []
    assert "unrelated histories" in result.output.lower()
    worktree = Path(result.temp_dir) / "worktree"
    assert not (worktree / "preset-ran.txt").exists()
    git(repo, "worktree", "remove", "--force", str(worktree))


def _unrelated_history_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = make_repo(tmp_path / "repo")
    git(repo, "checkout", "-q", "--orphan", "card/orphan")
    git(repo, "rm", "-q", "-f", "main.txt")
    (repo / "unrelated.txt").write_text("other\n", encoding="utf-8")
    git(repo, "add", "unrelated.txt")
    git(repo, "commit", "-qm", "feat: unrelated root")
    git(repo, "checkout", "-q", "main")
    board = write_board(
        tmp_path / "home",
        repo,
        presets={"verify": {"command": "touch preset-ran.txt"}},
    )
    return repo, board


def test_cli_run_text_and_json_report_a_failed_merge_without_a_preset_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    _repo, board = _unrelated_history_repo(tmp_path)

    code = cli.dispatch(_parse(["run", "--manifest", str(board), "--branch", "card/orphan", "--preset", "verify"]))
    text = capsys.readouterr().out
    assert code == 1
    assert "MERGE_FAILED" in text
    assert "preset verify exit" not in text
    assert "preset verify did not run" in text
    assert "unrelated histories" in text.lower()

    json_code = cli.dispatch(
        _parse(["run", "--manifest", str(board), "--branch", "card/orphan", "--preset", "verify", "--json"])
    )
    payload = json.loads(capsys.readouterr().out)
    assert json_code == 1
    assert payload["error"] == "MERGE_FAILED"
    assert payload["exit_code"] == 1
    assert "unrelated histories" in payload["output"].lower()


def test_lock_free_preset_skips_the_shared_preset_lock_but_keeps_the_host_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/lockfree", {"lock.txt": "ok\n"})
    board = _board(
        tmp_path,
        repo,
        presets={"verify": {"command": "true", "lock_free": True}},
    )
    settings = _settings(tmp_path)
    fake = _RecordingPlatform()
    monkeypatch.setattr(runner._platform, "current", lambda: fake)

    runner.integrate(board, ["card/lockfree"], "verify", settings=settings)

    assert (settings.state_dir / "verify.lock").exists()
    assert not (settings.state_dir / "locks" / "verify.lock").exists()


# --- CLI diagnostics and input errors (#49) --------------------------------


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="hermes-integrate")
    cli.setup(parser)
    return parser.parse_args(argv)


def test_cli_run_prints_preset_output_and_keep_json_reports_the_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/fail", {"fail.txt": "no\n"})
    board = write_board(
        tmp_path / "home",
        repo,
        presets={"verify": {"command": "echo diagnose-me; echo oops >&2; exit 3"}},
    )

    code = cli.dispatch(
        _parse(
            [
                "run",
                "--manifest",
                str(board),
                "--branch",
                "card/fail",
                "--preset",
                "verify",
                "--keep",
                "--json",
            ]
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["exit_code"] == 3
    assert "diagnose-me" in payload["output"]
    assert "oops" in payload["output"]
    worktree = Path(payload["temp_dir"]) / "worktree"
    assert worktree.is_dir()
    assert payload["cleaned"] is False
    git(repo, "worktree", "remove", "--force", str(worktree))

    text_code = cli.dispatch(
        _parse(
            [
                "run",
                "--manifest",
                str(board),
                "--branch",
                "card/fail",
                "--preset",
                "verify",
            ]
        )
    )
    text = capsys.readouterr().out
    assert text_code == 1
    assert "diagnose-me" in text
    assert "oops" in text


def test_pr_metadata_missing_out_dir_is_a_contract_error_and_gh_is_not_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    repo = make_repo(tmp_path / "repo")
    branch = make_branch(repo, "card/out", {"out.txt": "ok\n"})
    board = write_board(tmp_path / "home", repo)
    head = git(repo, "rev-parse", branch).stdout.strip()
    calls: list[object] = []
    monkeypatch.setattr(cli.pr_metadata, "open_pull_request", lambda *a, **k: calls.append((a, k)))

    code = cli.dispatch(
        _parse(
            [
                "pr-metadata",
                "--manifest",
                str(board),
                "--head",
                head,
                "--branch",
                "card/out",
                "--out",
                str(tmp_path / "missing" / "body.md"),
                "--open-pr",
                "--head-branch",
                "card/out",
            ]
        )
    )

    assert code == 2
    assert "OUT_UNWRITABLE" in capsys.readouterr().err
    assert calls == []


def test_cli_bad_inputs_return_exit_two_without_tracebacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    repo = make_repo(tmp_path / "repo")
    branch = make_branch(repo, "card/input", {"input.txt": "ok\n"})
    board = write_board(tmp_path / "home", repo)
    utf16_body = tmp_path / "utf16.md"
    utf16_body.write_bytes("## Summary\n\n- x\n".encode("utf-16"))

    code = cli.dispatch(
        _parse(
            [
                "pr-check",
                "--manifest",
                str(board),
                "--title",
                "feat: x",
                "--body-file",
                str(utf16_body),
                "--head",
                branch,
            ]
        )
    )
    assert code == 2
    assert "BODY_UNREADABLE" in capsys.readouterr().err

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    settings = _settings(tmp_path, tmp_worktree_root=str(blocker / "root"))
    board_model = manifest.load(board)
    with pytest.raises(ContractError) as tmp_root:
        runner.integrate(board_model, ["card/input"], "verify", settings=settings)
    assert tmp_root.value.code == "TMP_ROOT_INVALID"


def test_tmp_worktree_root_expands_a_tilde_under_the_users_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home-dir"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    repo = make_repo(tmp_path / "repo")
    make_branch(repo, "card/tilde", {"tilde.txt": "ok\n"})
    board = manifest.load(
        write_board(
            tmp_path / "hermes",
            repo,
            presets={"verify": {"command": "true"}},
        )
    )
    settings = config.Settings(tmp_worktree_root="~/integrate-tmp", state_dir=tmp_path / "state")

    result = runner.integrate(board, ["card/tilde"], "verify", settings=settings)

    assert result.exit_code == 0
    assert Path(result.temp_dir).parent == home / "integrate-tmp"


def test_utf8_bom_body_does_not_produce_a_false_missing_section(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    branch = make_branch(repo, "card/bom", {"bom.txt": "ok\n"})
    board = write_board(tmp_path / "home", repo, pr_metadata={"required_sections": ["Summary"]})
    body = tmp_path / "bom.md"
    body.write_bytes(b"\xef\xbb\xbf## Summary\n\n- x\n")
    head = git(repo, "rev-parse", branch).stdout.strip()

    code = cli.dispatch(
        _parse(
            [
                "pr-check",
                "--manifest",
                str(board),
                "--title",
                "fix: handle bom",
                "--body-file",
                str(body),
                "--head",
                head,
                "--json",
            ]
        )
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out) == []
