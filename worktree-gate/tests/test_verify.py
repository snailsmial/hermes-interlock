"""Regression tests for the host-wide verification queue, timeouts and receipts.

Every test drives the real machinery: a real subprocess, a real lock and a real
hard kill (``SIGKILL`` on POSIX, ``TerminateProcess`` on Windows). Nothing here
mocks the system under test.
"""

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from worktree_gate import _platform, cli, evidence, manifest, verify
from worktree_gate.errors import ContractError

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _python_command(code: str) -> str:
    """Quote a Python ``-c`` command for the POSIX shell that supervises presets."""
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def _spawn_grandchild_command(pidfile: Path, marker: Path | None = None) -> str:
    """A preset/hook command that starts a grandchild and records its native pid."""
    code = (
        "import pathlib, subprocess, sys; "
        "grandchild = subprocess.Popen([sys.executable, sys.argv[2], sys.argv[3]]); "
        "pathlib.Path(sys.argv[1]).write_text(str(grandchild.pid)); "
    )
    args = [str(pidfile), "-c", "import time; time.sleep(30)"]
    if marker is not None:
        code += "pathlib.Path(sys.argv[4]).write_text(sys.argv[5]); "
        args.extend([str(marker), "ran"])
    code += "grandchild.wait()"
    return " ".join([_python_command(code), *(shlex.quote(arg) for arg in args)])


def _hard_kill_signal() -> int:
    return getattr(signal, "SIGKILL", signal.SIGTERM)


def _preset(**kwargs: Any) -> manifest.Preset:
    base: dict[str, Any] = {"name": "unit", "command": "true"}
    base.update(kwargs)
    return manifest.Preset(**base)


def _pids_gone(pid, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _platform.process_alive(pid):
            return True
        time.sleep(0.05)
    return False


def _git_repo(repo: Path) -> str:
    """A one-commit git repo; verify records commit and tree, so the repo must be real."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "main.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-qm", "c"],
        check=True,
    )
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    return head.stdout.strip()


def _write_board(
    root: Path,
    repo: Path,
    slug: str,
    command: str,
    preset: str = "slow",
    *,
    board_slug: str | None = None,
    **preset_extra: Any,
) -> None:
    if not (repo / ".git").exists():
        _git_repo(repo)
    board_dir = root / "kanban" / "boards" / slug
    board_dir.mkdir(parents=True, exist_ok=True)
    preset_body: dict[str, Any] = {"command": command, "timeout_seconds": 120}
    preset_body.update(preset_extra)
    (board_dir / "orchestration.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "board_slug": board_slug or slug,
                "repo_root": str(repo),
                "base_ref": "refs/heads/main",
                "presets": {preset: preset_body},
            }
        ),
        encoding="utf-8",
    )


def _setup_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str = "true", preset: str = "slow", **preset_extra: Any
) -> tuple[Path, Path, Path, Path]:
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    _write_board(home, repo, "alpha", command, preset=preset, **preset_extra)
    key_path = state / "receipt.key"
    key = key_path if key_path.exists() else evidence.keygen(key_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_GATE_STATE_DIR", str(state))
    monkeypatch.setenv("HERMES_GATE_EVIDENCE_KEY_FILE", str(key))
    monkeypatch.setenv("HERMES_PROFILE", "builder")
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD", "HERMES_EVIDENCE_DIR"):
        monkeypatch.delenv(name, raising=False)
    return home, state, repo, key


def _cli_env(home: Path, state: Path, key: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "HERMES_HOME": str(home),
        "HERMES_GATE_STATE_DIR": str(state),
        "HERMES_GATE_EVIDENCE_KEY_FILE": str(key),
        "HERMES_PROFILE": "builder",
        "PYTHONPATH": str(PLUGIN_DIR),
    }


@pytest.mark.parametrize("boards", [("alpha", "alpha"), ("alpha", "beta")])
def test_verify_serializes_on_the_host_lock(tmp_path, boards):
    """Same board *and* different boards serialize: the queue is host-wide."""
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    repo.mkdir()
    log = tmp_path / "order.log"
    # platform: an unquoted backslash path loses its separators in the POSIX shell.
    target = shlex.quote(log.as_posix())
    command = f"sh -c {shlex.quote(f'echo begin >> {target}; sleep 0.6; echo end >> {target}')}"
    for slug in set(boards):
        _write_board(home, repo, slug, command)
    key = evidence.keygen(state / "receipt.key")
    env = _cli_env(home, state, key)

    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "worktree_gate.cli", "verify", "slow", "--board", slug, "--task", f"t{i}"],
            env=env,
            cwd=str(PLUGIN_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for i, slug in enumerate(boards)
    ]
    outs = [proc.communicate(timeout=120) for proc in procs]

    for proc, (out, err) in zip(procs, outs, strict=True):
        assert proc.returncode == 0, (out, err)
    summary = json.loads(outs[0][0])
    assert summary["preset"] == "slow"
    assert summary["exit_code"] == 0
    assert summary["timed_out"] is False
    assert Path(summary["receipt"]).is_file()
    assert all(Path(item).is_file() for item in summary["raw_output_paths"])
    assert log.read_text(encoding="utf-8").split() == ["begin", "end", "begin", "end"]
    assert (state / "verify.lock").exists()
    receipts = sorted((state / "receipts").glob("*.json"))
    assert len(receipts) == len(boards)
    for path in receipts:
        stored, signature = evidence.read_receipt(path)
        assert evidence.verify(evidence.validate_key(key), stored, signature)
        assert stored["externalParameters"]["preset"] == "slow"


def test_verify_runs_the_preset_in_the_repo_override(tmp_path):
    home, state, repo, tree = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo", tmp_path / "tree"
    repo.mkdir()
    tree.mkdir()
    head = _git_repo(tree)
    _write_board(home, repo, "alpha", _python_command("import os; print(os.getcwd())"), preset="where")
    key = evidence.keygen(state / "receipt.key")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "worktree_gate.cli",
            "verify",
            "where",
            "--board",
            "alpha",
            "--task",
            "t1",
            "--repo",
            str(tree),
        ],
        env=_cli_env(home, state, key),
        cwd=str(PLUGIN_DIR),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert Path(Path(summary["raw_output_paths"][0]).read_text(encoding="utf-8").strip()).samefile(tree)
    assert summary["commit"] == head
    stored, signature = evidence.read_receipt(Path(summary["receipt"]))
    assert evidence.verify(evidence.validate_key(key), stored, signature)
    assert stored["resolvedDependencies"]["commit"] == head
    assert stored["externalParameters"]["preset"] == "where"
    assert stored["builder"]["id"] == "hermes-gate/builder"


def test_lock_free_still_takes_the_host_lock_but_skips_the_preset_guard(tmp_path):
    state = tmp_path / "state"
    preset = _preset(name="free", command="true", lock_free=True)
    result = verify.run_preset(
        preset, board="alpha", task="t1", repo_root=tmp_path, state_dir=state, lock_timeout_seconds=5
    )
    assert result.exit_code == 0
    assert (state / "verify.lock").exists()
    assert not (state / "locks" / "free.lock").exists()


def test_preset_guard_refuses_a_second_run_of_the_same_preset(tmp_path):
    state = tmp_path / "state"
    guard = state / "locks" / "unit.lock"
    guard.parent.mkdir(parents=True)
    holder = os.open(guard, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    _platform.lock_exclusive(holder, timeout=1.0, path=guard, what="preset guard")
    try:
        with pytest.raises(ContractError) as exc:
            verify.run_preset(
                _preset(), board="alpha", task="t1", repo_root=tmp_path, state_dir=state, lock_timeout_seconds=0.3
            )
        assert exc.value.code == "LOCK_TIMEOUT"
        # the host lock was released on the way out, so nothing is wedged
        released = os.open(state / "verify.lock", os.O_RDWR)
        try:
            _platform.lock_exclusive(released, timeout=0.5, path=state / "verify.lock", what="verify lock")
        finally:
            os.close(released)
        free = verify.run_preset(
            _preset(name="unit", command="true", lock_free=True),
            board="alpha",
            task="t1",
            repo_root=tmp_path,
            state_dir=state,
            lock_timeout_seconds=0.3,
        )
        assert free.exit_code == 0
    finally:
        os.close(holder)


def test_timeout_kills_the_whole_process_group(tmp_path):
    state = tmp_path / "state"
    pidfile = tmp_path / "child.pid"
    started = time.monotonic()
    result = verify.run_preset(
        _preset(command=_spawn_grandchild_command(pidfile), timeout_seconds=1),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=state,
        grace_seconds=0.5,
    )
    assert time.monotonic() - started < 20
    assert result.timed_out is True
    assert result.exit_code == 124
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    assert _pids_gone(pid), f"grandchild {pid} survived the timeout"
    out, err = result.output_paths
    assert out.is_file() and err.is_file()


def test_config_default_timeout_applies_when_the_preset_declares_none(tmp_path):
    state = tmp_path / "state"
    result = verify.run_preset(
        _preset(command="sleep 30", timeout_seconds=0),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=state,
        grace_seconds=0.5,
        default_timeout_seconds=1,
    )
    assert result.timed_out is True
    assert result.exit_code == 124


def test_cleanup_hooks_run_and_are_killed_with_their_children(tmp_path):
    state = tmp_path / "state"
    marker, pidfile = tmp_path / "hook.marker", tmp_path / "hook.pid"
    result = verify.run_preset(
        _preset(command="true", cleanup_hooks=(_spawn_grandchild_command(pidfile, marker),)),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=state,
        hook_timeout_seconds=1,
        grace_seconds=0.5,
    )
    assert result.exit_code == 0
    assert marker.read_text(encoding="utf-8").strip() == "ran"
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    assert _pids_gone(pid), f"hook child {pid} survived"
    assert result.cleanup, "a timed-out cleanup hook must be reported"


def test_child_env_is_an_allowlist(tmp_path):
    state = tmp_path / "state"
    child = "import json, os; print(json.dumps(dict(os.environ)))"
    env = dict(os.environ, HERMES_TEST_SECRET="hunter2", MY_FLAG="on", OTHER_FLAG="off")
    result = verify.run_preset(
        _preset(
            command=f"{shlex.quote(sys.executable)} -c {shlex.quote(child)}",
            env_by_profile={"builder": ("MY_FLAG",)},
        ),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=state,
        env=env,
        profile="builder",
    )
    dumped = json.loads(result.output_paths[0].read_text(encoding="utf-8"))
    # /bin/sh (and the macOS loader) add a few variables of their own; none of
    # them carries parent environment data.
    shell_injected = {"PWD", "OLDPWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING"}
    if os.name == "nt":
        shell_injected |= {"EXEPATH", "MSYSTEM", "PLINK_PROTOCOL", "SYSTEMROOT", "WINDIR"}
    allowed = set(verify.SAFE_ENV) | {"HERMES_EVIDENCE_DIR", "MY_FLAG"} | shell_injected
    assert set(dumped) <= allowed, set(dumped) - allowed
    assert "HERMES_TEST_SECRET" not in dumped
    assert "OTHER_FLAG" not in dumped
    assert dumped["MY_FLAG"] == "on"
    assert Path(dumped["PWD"]) == tmp_path
    assert Path(dumped["HERMES_EVIDENCE_DIR"]) == result.evidence_dir
    assert result.evidence_dir.is_dir()
    assert all(Path(path).parent == result.evidence_dir for path in result.output_paths)


def test_both_streams_are_drained_and_bounded(tmp_path):
    state = tmp_path / "state"
    child = "import sys; sys.stdout.write('a' * 200000); sys.stdout.flush(); sys.stderr.write('b' * 200000)"
    result = verify.run_preset(
        _preset(command=f"{shlex.quote(sys.executable)} -c {shlex.quote(child)}"),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=state,
        max_capture_bytes=4096,
    )
    assert result.exit_code == 0
    out, err = result.output_paths
    assert out.stat().st_size == 4096
    assert err.stat().st_size == 4096
    assert out.read_bytes() == b"a" * 4096


def test_receipt_survives_a_sigkill_mid_write(tmp_path):
    receipts = tmp_path / "receipts"
    key = evidence.keygen(tmp_path / "receipt.key")
    code = f"""
import os, signal, sys
sys.path.insert(0, {str(PLUGIN_DIR)!r})
from pathlib import Path
from worktree_gate import evidence
os.replace = lambda src, dst: os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
key = evidence.validate_key({str(key)!r})
receipt = evidence.build_receipt(key=key, board="demo", task="t1", preset="unit", checks=("unit",),
                                 commit="c" * 40, tree="d" * 40, manifest_digest="sha256:" + "e" * 64,
                                 exit_code=0, timed_out=False, started=1.0, ended=2.0, runner="builder")
evidence.write_receipt(Path({str(receipts)!r}), receipt, evidence.sign(key, receipt))
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True)
    expected = -_hard_kill_signal() if hasattr(signal, "SIGKILL") else signal.SIGTERM
    assert proc.returncode == expected, proc.stderr
    published = list(receipts.glob("*.json")) if receipts.exists() else []
    assert published == [], "a killed publish must never leave a receipt-shaped file"
    for path in receipts.iterdir() if receipts.exists() else []:
        assert not path.name.endswith(".json"), f"{path.name} looks like a published receipt"
    # A killed process may leave its staging file, but that file is never
    # addressed as a receipt: readers glob *.json only.
    assert all(path.suffix == ".tmp" for path in receipts.iterdir())


def test_receipt_publish_is_one_rename_and_leaves_no_temp(tmp_path):
    key = evidence.validate_key(evidence.keygen(tmp_path / "receipt.key"))
    receipt = evidence.build_receipt(
        key=key,
        board="demo",
        task="t1",
        preset="unit",
        checks=("unit",),
        commit="d" * 40,
        tree="c" * 40,
        manifest_digest="sha256:" + "e" * 64,
        exit_code=0,
        timed_out=False,
        started=1.0,
        ended=2.0,
        runner="builder",
    )
    target = evidence.write_receipt(tmp_path / "receipts", receipt, evidence.sign(key, receipt))
    assert sorted(p.name for p in target.parent.iterdir()) == [target.name]
    stored, signature = evidence.read_receipt(target)
    assert evidence.verify(key, stored, signature)


def test_verify_help_documents_queue_allowlist_and_grace(capsys):
    with pytest.raises(SystemExit):
        cli.main(["verify", "--help"])
    out = capsys.readouterr().out
    for needle in ("host-wide", "SAFE_ENV", "SIGKILL", "grace", "cleanup_hooks", "lock_free"):
        assert needle in out, needle


def test_setsid_orphan_holding_pipe_does_not_wedge_verify_lock(tmp_path):
    state = tmp_path / "state"
    pidfile = tmp_path / "orphan.pid"
    orphan = (
        "import pathlib, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]], start_new_session=True, close_fds=False); "
        "pathlib.Path(sys.argv[3]).write_text(str(p.pid)); "
        "sys.stdout.write(sys.argv[4]); sys.stdout.flush()"
    )
    args = ["-c", "import time; time.sleep(10)", str(pidfile), "before"]
    child = " ".join([_python_command(orphan), *(shlex.quote(arg) for arg in args)])
    started = time.monotonic()
    try:
        result = verify.run_preset(
            _preset(command=child),
            board="alpha",
            task="t1",
            repo_root=tmp_path,
            state_dir=state,
            grace_seconds=0.2,
        )
        assert result.exit_code == 0
        assert time.monotonic() - started < 4.0
        assert "before" in result.output_paths[0].read_text(encoding="utf-8")
        held = os.open(state / "verify.lock", os.O_RDWR)
        try:
            _platform.lock_exclusive(held, timeout=0.5, path=state / "verify.lock", what="verify lock")
        finally:
            os.close(held)
    finally:
        if pidfile.is_file():
            try:
                os.kill(int(pidfile.read_text(encoding="utf-8").strip()), _hard_kill_signal())
            except (OSError, ValueError):
                pass


def test_same_second_runs_in_one_process_get_distinct_evidence_dirs(tmp_path):
    state = tmp_path / "state"
    first = verify.run_preset(
        _preset(command="echo first"), board="alpha", task="t1", repo_root=tmp_path, state_dir=state
    )
    second = verify.run_preset(
        _preset(command="echo second"), board="alpha", task="t1", repo_root=tmp_path, state_dir=state
    )
    assert first.evidence_dir != second.evidence_dir
    assert first.output_paths[0].read_text(encoding="utf-8").strip() == "first"
    assert second.output_paths[0].read_text(encoding="utf-8").strip() == "second"


def test_timeout_still_triggers_when_child_closes_pipes_early(tmp_path):
    state = tmp_path / "state"
    result = verify.run_preset(
        _preset(command="exec >/dev/null 2>&1; exec >&- 2>&-; sleep 10", timeout_seconds=1),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=state,
        grace_seconds=0.2,
    )
    assert result.timed_out is True
    assert result.exit_code == 124


@pytest.mark.parametrize("task", ["../escape", "a/b", ".", "", "-rf", "   "])
def test_verify_rejects_unsafe_task_names(monkeypatch, tmp_path, capsys, task):
    _, state, _, _ = _setup_cli(monkeypatch, tmp_path)
    rc = cli.main(["verify", "slow", "--board", "alpha", f"--task={task}"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "TASK_INVALID" in err
    assert not (tmp_path / "escape").exists()
    assert not list((state / "receipts").glob("*.json")) if (state / "receipts").exists() else True


def test_verify_rejects_env_task_traversal(monkeypatch, tmp_path, capsys):
    _setup_cli(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "../../evil")
    rc = cli.main(["verify", "slow", "--board", "alpha"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "TASK_INVALID" in err


@pytest.mark.parametrize("board", ["../escape", "bad/slug", "UPPER"])
def test_verify_rejects_unsafe_board_slug(monkeypatch, tmp_path, capsys, board):
    _setup_cli(monkeypatch, tmp_path)
    rc = cli.main(["verify", "slow", "--board", board, "--task", "t1"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "MANIFEST_INVALID" in err


def test_verify_rejects_mismatched_manifest_board_slug(monkeypatch, tmp_path, capsys):
    home, state, repo = tmp_path / "hermes", tmp_path / "state", tmp_path / "repo"
    repo.mkdir()
    _write_board(home, repo, "alpha", "true", board_slug="other")
    key = evidence.keygen(state / "receipt.key")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_GATE_STATE_DIR", str(state))
    monkeypatch.setenv("HERMES_GATE_EVIDENCE_KEY_FILE", str(key))
    rc = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "MANIFEST_INVALID" in err


def test_verify_and_write_receipt_reject_traversal_directly(tmp_path):
    key = evidence.validate_key(evidence.keygen(tmp_path / "receipt.key"))
    receipt = evidence.build_receipt(
        key=key,
        board="demo",
        task="../escape",
        preset="unit",
        checks=("unit",),
        commit="a" * 40,
        tree="b" * 40,
        manifest_digest="sha256:" + "c" * 64,
        exit_code=0,
        timed_out=False,
        started=1.0,
        ended=2.0,
        runner="builder",
    )
    with pytest.raises(ContractError) as exc:
        verify.run_preset(_preset(), board="alpha", task="../escape", repo_root=tmp_path, state_dir=tmp_path / "state")
    assert exc.value.code == "TASK_INVALID"
    with pytest.raises(ContractError) as exc2:
        evidence.write_receipt(tmp_path / "receipts", receipt, evidence.sign(key, receipt))
    assert exc2.value.code == "TASK_INVALID"


def test_verify_repo_override_still_forbids_key_inside_manifest_repo_root(monkeypatch, tmp_path, capsys):
    home, state, repo, _ = _setup_cli(monkeypatch, tmp_path)
    tree = tmp_path / "tree"
    tree.mkdir()
    planted = evidence.keygen(repo / "planted.key")
    monkeypatch.setenv("HERMES_GATE_EVIDENCE_KEY_FILE", str(planted))
    rc = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1", "--repo", str(tree)])
    err = capsys.readouterr().err
    assert rc == 2
    assert "RECEIPT_KEY_UNAVAILABLE" in err
    assert not (state / "receipts").exists()


def test_verify_cli_timeout_publishes_receipt_and_exits_2(monkeypatch, tmp_path, capsys):
    home, _, _, key_path = _setup_cli(monkeypatch, tmp_path, command="sleep 30", timeout_seconds=0)
    (home / "worktree-gate.yaml").write_text("cmd_timeout_seconds: 1\n", encoding="utf-8")
    rc = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "COMMAND_TIMEOUT" in captured.err
    summary = json.loads(captured.out)
    assert summary["timed_out"] is True
    assert summary["exit_code"] == 124
    receipt_path = Path(summary["receipt"])
    assert receipt_path.is_file()
    stored, signature = evidence.read_receipt(receipt_path)
    assert evidence.verify(evidence.validate_key(key_path), stored, signature)
    assert evidence.describe(stored)["exit_code"] == 124


def test_verify_cli_negative_paths(monkeypatch, tmp_path, capsys):
    _setup_cli(monkeypatch, tmp_path, workdir="missing-subdir")
    rc_missing_workdir = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1"])
    assert rc_missing_workdir == 2
    assert "WORKTREE_MISSING" in capsys.readouterr().err

    _setup_cli(monkeypatch, tmp_path)
    rc_unknown = cli.main(["verify", "nope", "--board", "alpha", "--task", "t1"])
    assert rc_unknown == 2
    assert "PRESET_UNKNOWN" in capsys.readouterr().err

    monkeypatch.delenv("HERMES_GATE_EVIDENCE_KEY_FILE", raising=False)
    monkeypatch.delenv("HERMES_REVIEW_EVIDENCE_KEY_FILE", raising=False)
    (tmp_path / "state" / "receipt.key").unlink(missing_ok=True)
    rc_nokey = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1"])
    assert rc_nokey == 2
    assert "RECEIPT_KEY_UNAVAILABLE" in capsys.readouterr().err


def test_verify_writes_no_receipt_when_the_shell_cannot_start(monkeypatch, tmp_path, capsys):
    _, state, _, _ = _setup_cli(monkeypatch, tmp_path)
    broken = tmp_path / "broken.exe"
    broken.write_text("", encoding="utf-8")
    monkeypatch.setattr(type(_platform.current()), "resolve_shell", lambda self, env=None: str(broken))
    rc = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "POSIX_SHELL_MISSING" in captured.err
    assert list((state / "receipts").glob("*.json")) == []


def test_verify_rejects_removed_functional_only_flag(monkeypatch, tmp_path, capsys):
    _setup_cli(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["verify", "slow", "--board", "alpha", "--task", "t1", "--functional-only"])
    assert exc.value.code == 2
    assert "--functional-only" in capsys.readouterr().err


def test_verify_cli_propagates_nonzero_exit_extra_safe_env_and_cleanup_output(monkeypatch, tmp_path, capsys):
    child = (
        "import json, os, sys; "
        "print(json.dumps({'extra': os.environ.get('MY_EXTRA'), 'hidden': os.environ.get('HIDDEN_VAR')})); "
        "sys.exit(7)"
    )
    home, _, _, key_path = _setup_cli(
        monkeypatch,
        tmp_path,
        command=f"{shlex.quote(sys.executable)} -c {shlex.quote(child)}",
        cleanup_hooks=("exit 9",),
    )
    (home / "worktree-gate.yaml").write_text("extra_safe_env:\n  - MY_EXTRA\n", encoding="utf-8")
    monkeypatch.setenv("MY_EXTRA", "forwarded")
    monkeypatch.setenv("HIDDEN_VAR", "secret")

    rc = cli.main(["verify", "slow", "--board", "alpha", "--task", "t1"])
    summary = json.loads(capsys.readouterr().out)
    assert rc == 7
    assert summary["exit_code"] == 7
    assert summary["timed_out"] is False
    assert summary["attempts"] == 1
    assert summary["cleanup"] == ["cleanup_hooks[0] exited 9"]
    dumped = json.loads(Path(summary["raw_output_paths"][0]).read_text(encoding="utf-8"))
    assert dumped == {"extra": "forwarded", "hidden": None}
    stored, signature = evidence.read_receipt(Path(summary["receipt"]))
    assert evidence.verify(evidence.validate_key(key_path), stored, signature)
    assert evidence.describe(stored)["exit_code"] == 7
    assert stored["result"]["attempts"] == 1


def test_verify_refuses_to_sign_when_the_tree_changes_during_the_run(monkeypatch, tmp_path, capsys):
    home, state, repo, key = _setup_cli(monkeypatch, tmp_path, command="echo drift >> main.txt", preset="unit")
    code = cli.main(["verify", "unit", "--board", "alpha", "--task", "t_drift"])
    assert code == 2
    assert "WORKTREE_DRIFT" in capsys.readouterr().err
    assert list((state / "receipts").glob("*.json")) == []


def test_verify_refuses_untracked_file_hidden_by_config(monkeypatch, tmp_path, capsys):
    _home, state, repo, _key = _setup_cli(monkeypatch, tmp_path)
    subprocess.run(["git", "-C", str(repo), "config", "status.showUntrackedFiles", "no"], check=True)
    (repo / "hidden.txt").write_text("not committed\n", encoding="utf-8")

    assert cli.main(["verify", "slow", "--board", "alpha", "--task", "t_hidden"]) == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err
    assert (repo / "hidden.txt").is_file()
    assert list((state / "receipts").glob("*.json")) == []


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_verify_refuses_edit_hidden_by_index_flags(monkeypatch, tmp_path, capsys, flag):
    _home, state, repo, _key = _setup_cli(monkeypatch, tmp_path)
    subprocess.run(["git", "-C", str(repo), "update-index", flag, "main.txt"], check=True)
    (repo / "main.txt").write_text("edited\n", encoding="utf-8")

    assert cli.main(["verify", "slow", "--board", "alpha", "--task", "t_flagged"]) == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err
    assert (repo / "main.txt").read_text(encoding="utf-8") == "edited\n"
    assert list((state / "receipts").glob("*.json")) == []


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_verify_refuses_root_file_hidden_from_a_subdirectory_repo(monkeypatch, tmp_path, capsys, flag):
    _home, state, repo, _key = _setup_cli(monkeypatch, tmp_path)
    sub = repo / "sub"
    sub.mkdir()
    subprocess.run(["git", "-C", str(repo), "update-index", flag, "main.txt"], check=True)
    (repo / "main.txt").write_text("edited\n", encoding="utf-8")

    rc = cli.main(["verify", "slow", "--board", "alpha", "--task", "t_subflagged", "--repo", str(sub)])
    assert rc == 2
    assert "WORKTREE_DIRTY" in capsys.readouterr().err
    assert (repo / "main.txt").read_text(encoding="utf-8") == "edited\n"
    assert list((state / "receipts").glob("*.json")) == []


def test_verify_refuses_when_manifest_changes_during_run(monkeypatch, tmp_path, capsys):
    manifest_file = tmp_path / "hermes" / "kanban" / "boards" / "alpha" / "orchestration.json"
    command = _python_command(
        f"import pathlib; p=pathlib.Path({manifest_file.as_posix()!r}); p.write_bytes(p.read_bytes()+bytes([10]))"
    )
    _home, state, _repo, _key = _setup_cli(monkeypatch, tmp_path, command=command, preset="slow")

    assert cli.main(["verify", "slow", "--board", "alpha", "--task", "t_manifest"]) == 2
    assert "MANIFEST_DRIFT" in capsys.readouterr().err
    assert manifest_file.read_bytes().endswith(b"\n")
    assert list((state / "receipts").glob("*.json")) == []


def test_verify_ignores_repository_selecting_git_env(monkeypatch, tmp_path, capsys):
    _home, _state, repo, _key = _setup_cli(monkeypatch, tmp_path)
    other = tmp_path / "other"
    _git_repo(other)
    (other / "other.txt").write_text("another repository\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other), "add", "other.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(other),
            "-c",
            "user.name=gate",
            "-c",
            "user.email=gate@example.invalid",
            "commit",
            "-qm",
            "other",
        ],
        check=True,
    )
    other_head = subprocess.run(
        ["git", "-C", str(other), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    repo_head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert other_head != repo_head
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))

    assert cli.main(["verify", "slow", "--board", "alpha", "--task", "t_env"]) == 0
    summary = json.loads(capsys.readouterr().out)
    stored, _signature = evidence.read_receipt(Path(summary["receipt"]))
    assert evidence.describe(stored)["commit"] == repo_head
    assert evidence.describe(stored)["commit"] != other_head


def test_pre_verify_command_quotes_a_repo_path_with_metacharacters(tmp_path):
    from worktree_gate import preverify

    repo = tmp_path / "repo; rm -rf x $(id)"
    ctx = preverify.Context(
        board="demo",
        task="t1",
        repo=repo,
        commit="a" * 40,
        tree="b" * 40,
        manifest_digest="sha256:" + "c" * 64,
        required=("unit",),
        root=tmp_path,
        state_dir=tmp_path / "state",
    )
    command = preverify._verify_command(ctx, "unit")
    assert shlex.quote(str(repo)) in command


def test_overlay_workdir_symlink_outside_repository_is_refused(tmp_path):
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    try:
        (repo / "link").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create directory symlink on this host: {exc}")
    with pytest.raises(ContractError) as exc:
        verify.run_preset(
            _preset(workdir="link"),
            board="alpha",
            task="t1",
            repo_root=repo,
            state_dir=tmp_path / "state",
            grace_seconds=0.2,
        )
    assert exc.value.code == "MANIFEST_INVALID"


def test_max_attempts_retries_until_success(tmp_path):
    counter = tmp_path / "attempts"
    code = (
        "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
        "n = int(p.read_text()) + 1 if p.exists() else 1; p.write_text(str(n)); "
        "sys.exit(0 if n >= 3 else 1)"
    )
    command = " ".join([_python_command(code), shlex.quote(str(counter))])
    result = verify.run_preset(
        _preset(command=command, max_attempts=3),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        grace_seconds=0.2,
    )
    assert result.exit_code == 0
    assert counter.read_text() == "3"


def test_max_attempts_stops_after_the_declared_limit(tmp_path):
    counter = tmp_path / "attempts"
    code = (
        "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
        "n = int(p.read_text()) + 1 if p.exists() else 1; p.write_text(str(n)); sys.exit(1)"
    )
    command = " ".join([_python_command(code), shlex.quote(str(counter))])
    result = verify.run_preset(
        _preset(command=command, max_attempts=3),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        grace_seconds=0.2,
    )
    assert result.exit_code == 1
    assert counter.read_text() == "3"


def test_max_attempts_preserves_every_attempt_log_and_records_the_count(tmp_path):
    code = (
        "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
        "n = int(p.read_text()) + 1 if p.exists() else 1; p.write_text(str(n)); "
        "print(f'attempt {n}'); sys.exit(1)"
    )
    command = " ".join([_python_command(code), shlex.quote(str(tmp_path / "attempts"))])
    result = verify.run_preset(
        _preset(command=command, max_attempts=3),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        grace_seconds=0.2,
    )
    assert result.attempts == 3
    for index in (1, 2, 3):
        suffix = "" if index == 1 else f".{index}"
        assert (result.evidence_dir / f"stdout{suffix}.log").read_text(encoding="utf-8").strip() == f"attempt {index}"
        assert (result.evidence_dir / f"stderr{suffix}.log").is_file()
    assert result.output_paths[0].read_text(encoding="utf-8").strip() == "attempt 3"


def test_a_symlink_loop_workdir_fails_without_a_runtime_error(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    loop = repo / "loop"
    os.symlink(loop, loop)
    original_resolve = Path.resolve

    def resolve(self, *args, **kwargs):
        if self == loop:
            raise RuntimeError(f"Symlink loop from {self!r}")
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(ContractError) as exc:
        verify.run_preset(
            _preset(command="true", workdir="loop"),
            board="alpha",
            task="t1",
            repo_root=repo,
            state_dir=tmp_path / "state",
            grace_seconds=0.2,
        )
    assert exc.value.code == "WORKTREE_MISSING"


def test_background_child_with_redirected_output_does_not_survive_verify(tmp_path):
    state = tmp_path / "state"
    pidfile = tmp_path / "background.pid"
    background = (
        "import pathlib, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid))"
    )
    command = " ".join([_python_command(background), shlex.quote(str(pidfile))])
    pid = None
    try:
        result = verify.run_preset(
            _preset(command=command),
            board="alpha",
            task="t1",
            repo_root=tmp_path,
            state_dir=state,
            grace_seconds=0.2,
        )
        assert result.exit_code == 0
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        assert _pids_gone(pid, timeout=3.0), "a background child in the preset's process group survived"
    finally:
        if pid is not None and _platform.process_alive(pid):
            try:
                os.kill(pid, _hard_kill_signal())
            except OSError:
                pass
