"""Platform seam: POSIX-only imports stay optional and Windows paths are injectable.

The host running this suite is not necessarily native Windows, so the Windows
backend's OS calls (``msvcrt``, Job Objects, ACL helpers, console handles) are
exercised through the seam's own overridable helpers. Native Windows CI covers
the real syscalls.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from worktree_gate import _platform, cli, evidence, manifest, verify
from worktree_gate.errors import ContractError

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _open_binary(path: Path, flags: int, mode: int = 0o600) -> int:
    return os.open(path, flags | getattr(os, "O_BINARY", 0), mode)


class _FakeMsvcrt:
    """In-memory stand-in for ``msvcrt.locking`` using per-handle range keys."""

    LK_NBLCK = 1
    LK_UNLCK = 2

    def __init__(self) -> None:
        self.calls: list[tuple[int, int, int]] = []
        self._held: set[tuple[int, int, int]] = set()

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        info = os.fstat(fd)
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        key = (info.st_ino, offset, nbytes)
        self.calls.append((mode, nbytes, offset))
        if mode == self.LK_UNLCK:
            self._held.discard(key)
            return
        if key in self._held:
            raise OSError(errno.EACCES, "locked")
        self._held.add(key)


class _FakeConsoleMsvcrt:
    def __init__(self, keys: str = "") -> None:
        self.keys = list(keys)

    def kbhit(self) -> bool:
        return bool(self.keys)

    def getwch(self) -> str:
        return self.keys.pop(0)


class _FakeJob:
    def __init__(self) -> None:
        self.assigned: list[Any] = []
        self.closed = False

    def assign(self, proc: Any) -> None:
        self.assigned.append(proc)

    def close(self) -> None:
        self.closed = True
        for proc in self.assigned:
            if proc.poll() is None:
                proc.kill()


def _windows_lock_backend(monkeypatch: pytest.MonkeyPatch) -> tuple[_platform.WindowsPlatform, Any]:
    backend = _platform.WindowsPlatform()
    if os.name == "nt":
        return backend, None
    fake = _FakeMsvcrt()
    monkeypatch.setattr(_platform, "_load_msvcrt", lambda: fake)
    return backend, fake


def _preset(**kwargs: Any) -> manifest.Preset:
    base: dict[str, Any] = {"name": "unit", "command": "true"}
    base.update(kwargs)
    return manifest.Preset(**base)


def test_importing_and_registering_needs_no_posix_only_modules(tmp_path: Path) -> None:
    script = f"""
import sys
from importlib.abc import MetaPathFinder

BLOCKED = {{"fcntl", "termios"}}

class Blocker(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {{fullname!r}}")
        return None

sys.meta_path.insert(0, Blocker())
sys.path.insert(0, {str(PLUGIN_DIR)!r})

from worktree_gate import _platform, cli, config, errors, evidence, harvest, manifest, preverify, verify, worktrees

class Ctx:
    def __init__(self):
        self.commands = []
        self.hooks = []
    def register_cli_command(self, *args, **kwargs):
        self.commands.append((args, kwargs))
    def register_hook(self, name, callback):
        self.hooks.append((name, callback))

ctx = Ctx()
import worktree_gate
worktree_gate.register(ctx)
assert ctx.commands and ctx.commands[0][0][0] == "gate", ctx.commands
assert ctx.hooks and ctx.hooks[0][0] == "pre_verify", ctx.hooks
assert _platform.current().resolve_shell()
print("ok")
"""
    env = dict(os.environ, HERMES_HOME=str(tmp_path / "hermes"))
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_windows_locks_use_a_range_away_from_the_owner_and_time_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, fake = _windows_lock_backend(monkeypatch)
    path = tmp_path / "verify.lock"
    first = _open_binary(path, os.O_RDWR | os.O_CREAT)
    second = _open_binary(path, os.O_RDWR | os.O_CREAT)
    try:
        backend.lock_exclusive(first, timeout=0.5, path=path, what="verify alpha/t1")
        backend.write_lock_owner(first, f"{os.getpid()} verify alpha/t1\n")
        owner = path.read_bytes()
        assert owner.startswith(f"{os.getpid()} verify alpha/t1".encode())
        assert len(owner) > len(f"{os.getpid()} verify alpha/t1")
        if fake is not None:
            assert fake.calls[0][0] == fake.LK_NBLCK
            locked_offset = fake.calls[0][2]
            assert locked_offset >= 4096
            assert locked_offset >= len(owner)

        started = time.monotonic()
        with pytest.raises(ContractError) as exc:
            backend.lock_exclusive(second, timeout=0.15, path=path, what="verify alpha/t1")
        elapsed = time.monotonic() - started
        assert exc.value.code == "LOCK_TIMEOUT"
        assert 0.1 <= elapsed < 1.5

        backend.unlock(first)
        backend.lock_exclusive(second, timeout=0.5, path=path, what="verify alpha/t1")
        backend.unlock(second)
    finally:
        os.close(first)
        os.close(second)


def test_verify_routes_locks_and_supervision_through_the_injected_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: dict[str, Any] = {"locks": [], "unlocks": 0}

    class FakePlatform:
        attestation_label = "CONIN$/CONOUT$"

        def lock_exclusive(self, fd: int, *, timeout: float | None, path: Path, what: str) -> None:
            calls["locks"].append((Path(path), timeout, what))

        def unlock(self, fd: int) -> None:
            calls["unlocks"] += 1

        def write_lock_owner(self, fd: int, text: str) -> None:
            calls["owner"] = text

        def supervise(
            self,
            command: str,
            *,
            cwd: Path,
            env: dict[str, str],
            out_path: Path,
            err_path: Path,
            timeout: float | None,
            grace_seconds: float,
            max_capture_bytes: int,
        ) -> tuple[int, bool]:
            calls["supervise"] = {
                "command": command,
                "cwd": cwd,
                "env": dict(env),
                "out_path": out_path,
                "err_path": err_path,
                "timeout": timeout,
                "grace_seconds": grace_seconds,
                "max_capture_bytes": max_capture_bytes,
            }
            out_path.write_bytes(b"ok\n")
            err_path.write_bytes(b"")
            return 0, False

    monkeypatch.setattr(_platform, "current", lambda: FakePlatform())
    result = verify.run_preset(
        _preset(command="echo ok", timeout_seconds=7),
        board="alpha",
        task="t1",
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
    )
    assert result.exit_code == 0
    assert result.output_paths[0].read_bytes() == b"ok\n"
    assert [item[2] for item in calls["locks"]] == ["verify alpha/t1", "preset unit"]
    assert calls["unlocks"] == 2
    assert calls["owner"].startswith(f"{os.getpid()} ")
    supervised = calls["supervise"]
    assert supervised["command"] == "echo ok"
    assert supervised["cwd"] == tmp_path
    assert supervised["timeout"] == 7
    assert supervised["env"]["HERMES_EVIDENCE_DIR"] == str(result.evidence_dir)
    assert "HERMES_TEST_SECRET" not in supervised["env"]


def test_verify_lock_timeout_through_injected_windows_backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    backend, _ = _windows_lock_backend(monkeypatch)
    monkeypatch.setattr(_platform, "current", lambda: backend)
    state = tmp_path / "state"
    guard = state / "locks" / "unit.lock"
    guard.parent.mkdir(parents=True)
    holder = _open_binary(guard, os.O_RDWR | os.O_CREAT)
    try:
        backend.lock_exclusive(holder, timeout=None, path=guard, what="test holder")
        with pytest.raises(ContractError) as exc:
            verify.run_preset(
                _preset(command="true"),
                board="alpha",
                task="t1",
                repo_root=tmp_path,
                state_dir=state,
                lock_timeout_seconds=0.15,
            )
        assert exc.value.code == "LOCK_TIMEOUT"
    finally:
        backend.unlock(holder)
        os.close(holder)


def test_windows_shell_resolution_refuses_cmd_and_reports_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _platform.WindowsPlatform()
    with pytest.raises(ContractError) as exc:
        backend.resolve_shell({"PATH": ""})
    assert exc.value.code == "POSIX_SHELL_MISSING"

    cmd = tmp_path / "cmd.exe"
    cmd.write_text("", encoding="utf-8")
    with pytest.raises(ContractError) as exc:
        backend.resolve_shell({"PATH": "", "HERMES_GATE_SHELL": str(cmd)})
    assert exc.value.code == "POSIX_SHELL_MISSING"

    configured = tmp_path / "bash.exe"
    configured.write_text("", encoding="utf-8")
    assert backend.resolve_shell({"PATH": "", "HERMES_GATE_SHELL": str(configured)}) == str(configured)

    git_bash = tmp_path / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.write_text("", encoding="utf-8")
    assert backend.resolve_shell({"PATH": "", "ProgramFiles": str(tmp_path)}) == str(git_bash)

    on_path = tmp_path / "bin" / "sh.exe"
    on_path.parent.mkdir()
    on_path.write_text("", encoding="utf-8")
    on_path.chmod(0o755)
    assert backend.resolve_shell({"PATH": str(on_path.parent)}) == str(on_path)


def _executable_shell(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("directory", ("System32", "Sysnative", "WindowsApps"))
def test_windows_shell_rejects_wsl_bash_from_system_directories(tmp_path: Path, directory: str) -> None:
    backend = _platform.WindowsPlatform()
    wsl_bash = _executable_shell(tmp_path / directory / "bash.exe")
    with pytest.raises(ContractError) as exc:
        backend.resolve_shell({"PATH": str(wsl_bash.parent)})
    assert exc.value.code == "POSIX_SHELL_MISSING"
    with pytest.raises(ContractError) as configured:
        backend.resolve_shell({"PATH": "", "HERMES_GATE_SHELL": str(wsl_bash)})
    assert configured.value.code == "POSIX_SHELL_MISSING"


def test_windows_shell_prefers_git_install_root_over_path_and_wsl(tmp_path: Path) -> None:
    backend = _platform.WindowsPlatform()
    git_bash = _executable_shell(tmp_path / "gitroot" / "Git" / "bin" / "bash.exe")
    wsl_bash = _executable_shell(tmp_path / "Windows" / "System32" / "bash.exe")
    path_sh = _executable_shell(tmp_path / "pathbin" / "sh.exe")
    env = {
        "ProgramFiles": str(tmp_path / "gitroot"),
        "PATH": os.pathsep.join([str(wsl_bash.parent), str(path_sh.parent)]),
    }
    assert backend.resolve_shell(env) == str(git_bash)


def test_windows_shell_path_search_ignores_relative_entries_and_the_current_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _platform.WindowsPlatform()
    checkout = tmp_path / "checkout"
    _executable_shell(checkout / "sh.exe")
    _executable_shell(checkout / "bin" / "sh.exe")
    monkeypatch.chdir(checkout)
    for path_value in ("", ".", "bin"):
        with pytest.raises(ContractError) as exc:
            backend.resolve_shell({"PATH": path_value})
        assert exc.value.code == "POSIX_SHELL_MISSING"
    with pytest.raises(ContractError) as configured:
        backend.resolve_shell({"PATH": ".", "HERMES_GATE_SHELL": "sh.exe"})
    assert configured.value.code == "POSIX_SHELL_MISSING"
    with pytest.raises(ContractError) as relative:
        backend.resolve_shell({"PATH": ".", "HERMES_GATE_SHELL": f".{os.sep}sh.exe"})
    assert relative.value.code == "POSIX_SHELL_MISSING"


def test_windows_shell_bare_configured_name_resolves_the_exe_extension(tmp_path: Path) -> None:
    backend = _platform.WindowsPlatform()
    bash = _executable_shell(tmp_path / "gitbin" / "bash.exe")
    sh = _executable_shell(tmp_path / "shbin" / "sh.exe")
    assert backend.resolve_shell({"PATH": str(bash.parent), "HERMES_GATE_SHELL": "bash"}) == str(bash)
    assert backend.resolve_shell({"PATH": str(sh.parent), "HERMES_GATE_SHELL": "sh"}) == str(sh)


def test_windows_shell_ignores_relative_git_install_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    backend = _platform.WindowsPlatform()
    _executable_shell(tmp_path / "Git" / "bin" / "bash.exe")
    _executable_shell(tmp_path / "gitroot" / "Git" / "bin" / "bash.exe")
    monkeypatch.chdir(tmp_path)
    for root in (".", "gitroot"):
        with pytest.raises(ContractError) as exc:
            backend.resolve_shell({"PATH": "", "ProgramFiles": root})
        assert exc.value.code == "POSIX_SHELL_MISSING"


def test_a_shell_that_cannot_start_is_a_named_contract_error_on_every_os(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posix = _platform.PosixPlatform()
    absent = tmp_path / "absent-sh"
    monkeypatch.setattr(posix, "resolve_shell", lambda env=None: str(absent))
    with pytest.raises(ContractError) as posix_exc:
        posix.supervise(
            "true",
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")},
            out_path=tmp_path / "posix-out.log",
            err_path=tmp_path / "posix-err.log",
            timeout=5,
            grace_seconds=0.5,
            max_capture_bytes=4096,
        )
    assert posix_exc.value.code == "POSIX_SHELL_MISSING"

    job = _FakeJob()
    monkeypatch.setattr(_platform, "_create_windows_job", lambda: job)
    broken = tmp_path / "broken.exe"
    broken.write_text("", encoding="utf-8")
    monkeypatch.setenv("HERMES_GATE_SHELL", str(broken))
    with pytest.raises(ContractError) as windows_exc:
        _platform.WindowsPlatform().supervise(
            "true",
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")},
            out_path=tmp_path / "win-out.log",
            err_path=tmp_path / "win-err.log",
            timeout=5,
            grace_seconds=0.5,
            max_capture_bytes=4096,
        )
    assert windows_exc.value.code == "POSIX_SHELL_MISSING"
    assert job.closed is True


def test_windows_supervision_drains_streams_and_kills_on_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HERMES_GATE_SHELL", sys.executable)
    backend = _platform.WindowsPlatform()
    job = _FakeJob()
    monkeypatch.setattr(_platform, "_create_windows_job", lambda: job)
    out_path, err_path = tmp_path / "stdout.log", tmp_path / "stderr.log"

    exit_code, timed_out = backend.supervise(
        "import sys; sys.stdout.write('hello'); sys.stderr.write('oops'); raise SystemExit(3)",
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "")},
        out_path=out_path,
        err_path=err_path,
        timeout=5,
        grace_seconds=0.5,
        max_capture_bytes=4096,
    )
    assert (exit_code, timed_out) == (3, False)
    assert out_path.read_bytes() == b"hello"
    assert err_path.read_bytes() == b"oops"
    assert len(job.assigned) == 1
    assert job.closed is True

    timed_job = _FakeJob()
    monkeypatch.setattr(_platform, "_create_windows_job", lambda: timed_job)
    started = time.monotonic()
    exit_code, timed_out = backend.supervise(
        "import time; time.sleep(30)",
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "")},
        out_path=tmp_path / "timeout-out.log",
        err_path=tmp_path / "timeout-err.log",
        timeout=0.2,
        grace_seconds=0.2,
        max_capture_bytes=4096,
    )
    assert (exit_code, timed_out) == (124, True)
    assert time.monotonic() - started < 5
    assert len(timed_job.assigned) == 1
    assert timed_job.closed is True


def test_windows_console_refuses_a_non_interactive_process(monkeypatch: pytest.MonkeyPatch) -> None:
    class NotATty:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(_platform.sys, "stdin", NotATty())
    monkeypatch.setattr(_platform.sys, "stdout", NotATty())
    with pytest.raises(ContractError) as exc:
        _platform.WindowsPlatform().open_attestation_tty()
    assert exc.value.code == "TTY_REQUIRED"


def test_windows_console_refuses_when_handles_cannot_be_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    class ATty:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(_platform.sys, "stdin", ATty())
    monkeypatch.setattr(_platform.sys, "stdout", ATty())

    def deny() -> tuple[int, int]:
        raise OSError(6, "no console attached")

    monkeypatch.setattr(_platform, "_open_windows_console", deny)
    with pytest.raises(ContractError) as exc:
        _platform.WindowsPlatform().open_attestation_tty()
    assert exc.value.code == "TTY_REQUIRED"


def test_windows_attestation_reads_with_msvcrt_and_times_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_platform, "_load_msvcrt", lambda: _FakeConsoleMsvcrt("ab\r"))
    in_path, out_path = tmp_path / "in", tmp_path / "out"
    in_fd = _open_binary(in_path, os.O_RDWR | os.O_CREAT)
    out_fd = _open_binary(out_path, os.O_RDWR | os.O_CREAT)
    tty = _platform._WindowsAttestationTty(in_fd, out_fd)
    tty.write("nonce: ")
    assert out_path.read_bytes() == b"nonce: "
    assert tty.read_line(1.0) == "ab"
    tty.close()

    monkeypatch.setattr(_platform, "_load_msvcrt", lambda: _FakeConsoleMsvcrt(""))
    in_fd = _open_binary(tmp_path / "in2", os.O_RDWR | os.O_CREAT)
    out_fd = _open_binary(tmp_path / "out2", os.O_RDWR | os.O_CREAT)
    tty = _platform._WindowsAttestationTty(in_fd, out_fd)
    try:
        with pytest.raises(ContractError) as exc:
            tty.read_line(0.05)
        assert exc.value.code == "ATTESTATION_FAILED"
    finally:
        tty.close()


def test_cli_open_attestation_tty_uses_the_platform_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()

    class FakePlatform:
        def open_attestation_tty(self) -> object:
            return sentinel

    monkeypatch.setattr(_platform, "current", lambda: FakePlatform())
    assert cli.open_attestation_tty() is sentinel


def test_validate_key_fails_closed_when_permissions_cannot_be_verified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key_path = tmp_path / "receipt.key"
    key_path.write_bytes(b"k" * 32)
    key_path.chmod(0o600)

    class Unverifiable:
        key_permission_detail = "key ACL cannot be verified"

        def key_permissions_ok(self, path: Path) -> bool:
            return False

    monkeypatch.setattr(_platform, "current", lambda: Unverifiable())
    with pytest.raises(ContractError) as exc:
        evidence.validate_key(key_path)
    assert exc.value.code == "RECEIPT_KEY_UNAVAILABLE"


def test_windows_acl_helpers_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key_path = tmp_path / "receipt.key"
    key_path.write_bytes(b"k" * 32)

    def cannot_verify(path: Path) -> bool:
        raise OSError("GetNamedSecurityInfoW failed")

    def cannot_restrict(path: Path) -> None:
        raise OSError("SetNamedSecurityInfoW failed")

    monkeypatch.setattr(_platform, "_windows_acl_is_private", cannot_verify)
    monkeypatch.setattr(_platform, "_windows_acl_restrict", cannot_restrict)
    backend = _platform.WindowsPlatform()
    assert backend.key_permissions_ok(key_path) is False
    with pytest.raises(ContractError) as exc:
        backend.restrict_key(key_path)
    assert exc.value.code == "RECEIPT_KEY_UNAVAILABLE"


def test_keygen_asks_platform_to_restrict_the_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    restricted: list[Path] = []

    class FakePlatform:
        def restrict_key(self, path: Path) -> None:
            restricted.append(Path(path))

    monkeypatch.setattr(_platform, "current", lambda: FakePlatform())
    key_path = evidence.keygen(tmp_path / "receipt.key")
    assert restricted == [key_path]
    assert len(key_path.read_bytes()) == evidence.KEY_MIN_BYTES


def test_posix_defaults_are_unchanged() -> None:
    backend = _platform.PosixPlatform()
    assert backend.resolve_shell() == "/bin/sh"
    assert backend.attestation_label == "/dev/tty"
    assert backend.is_windows is False


def test_migrating_presets_does_not_need_os_fchmod_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """CPython only ships ``os.fchmod`` on Windows from 3.13; 3.11/3.12 must still migrate."""
    monkeypatch.setattr(_platform, "current", lambda: _platform.WindowsPlatform())
    monkeypatch.delattr(os, "fchmod", raising=False)
    assert not hasattr(os, "fchmod")

    path = tmp_path / "orchestration.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "board_slug": "demo",
                "repo_root": str(tmp_path),
                "base_ref": "refs/heads/main",
                "worktree_dir": ".worktrees",
                "branch_prefix": "wt/",
                "presets": {"unit": "pytest -q"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    path.chmod(0o640)

    payload = manifest.load_json(path)
    payload["schema_version"] = 2
    payload["presets"] = {"unit": {"command": "pytest -q"}}
    staged = cli._stage_manifest(path, payload)
    try:
        assert manifest.load_manifest(staged).schema_version == 2
        if os.name != "nt":
            assert stat.S_IMODE(staged.stat().st_mode) == 0o640
    finally:
        staged.unlink(missing_ok=True)

    dry = cli.migrate_board_presets(path, None, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["written"] is False
    assert manifest.load_json(path)["schema_version"] == 1

    applied = cli.migrate_board_presets(path, None, dry_run=False)
    assert applied["written"] is True
    migrated = manifest.load_manifest(path)
    assert migrated.schema_version == 2
    assert migrated.presets["unit"].command == "pytest -q"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_windows_staged_mode_failure_is_a_contract_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_platform, "current", lambda: _platform.WindowsPlatform())
    path = tmp_path / "orchestration.json"
    path.write_text("{}\n", encoding="utf-8")

    def deny(target: Any, mode: int) -> None:
        raise PermissionError(13, "denied", str(target))

    monkeypatch.setattr(os, "chmod", deny)
    with pytest.raises(ContractError) as exc:
        cli._stage_manifest(path, {"schema_version": 2})
    assert exc.value.code == "MANIFEST_WRITE_FAILED"
    assert list(tmp_path.glob(".orchestration.json.*.tmp")) == []


def test_windows_process_is_created_suspended_and_assigned_before_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HERMES_GATE_SHELL", sys.executable)
    backend = _platform.WindowsPlatform()
    job = _FakeJob()
    monkeypatch.setattr(_platform, "_create_windows_job", lambda: job)
    events: list[str] = []
    seen: dict[str, Any] = {}

    real_popen = subprocess.Popen

    def fake_popen(argv, **kwargs):
        events.append("popen")
        seen["creationflags"] = kwargs.pop("creationflags", 0)
        proc = real_popen(argv, **kwargs)
        original_assign = job.assign

        def assign(assigned):
            events.append("assign")
            original_assign(assigned)

        job.assign = assign  # type: ignore[method-assign]
        return proc

    monkeypatch.setattr(_platform.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(_platform, "_resume_windows_process", lambda proc: events.append("resume"))

    exit_code, timed_out = backend.supervise(
        "import sys; sys.stdout.write('ok'); raise SystemExit(0)",
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "")},
        out_path=tmp_path / "stdout.log",
        err_path=tmp_path / "stderr.log",
        timeout=5,
        grace_seconds=0.5,
        max_capture_bytes=4096,
    )
    assert (exit_code, timed_out) == (0, False)
    assert seen["creationflags"] & 0x00000004, "the Windows child must be created suspended"
    assert events == ["popen", "assign", "resume"]
    assert (tmp_path / "stdout.log").read_bytes() == b"ok"
