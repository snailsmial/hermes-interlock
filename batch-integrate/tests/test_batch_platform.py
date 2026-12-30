"""Platform seam: POSIX-only imports stay optional and Windows paths are injectable.

The host running this suite is not necessarily native Windows, so the Windows
backend's OS calls (Job Objects, ACL helpers) are exercised through the seam's
own overridable helpers. Native Windows CI covers the real syscalls.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import support
from batch_integrate import _platform, receipt_store, runner
from batch_integrate.errors import ContractError

PLUGIN_DIR = Path(__file__).resolve().parents[1]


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


def test_importing_batch_integrate_needs_no_posix_only_modules() -> None:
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

from batch_integrate import _platform, cli, config, errors, gitcmd
from batch_integrate import manifest, pr_check, pr_metadata, receipt_store, runner
print("ok")
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_runner_delegates_process_tree_supervision_to_the_platform_seam() -> None:
    source = (PLUGIN_DIR / "batch_integrate" / "runner.py").read_text(encoding="utf-8")
    assert "killpg" not in source
    assert "SIGKILL" not in source
    assert "_platform.supervise" in source


def test_posix_defaults_are_unchanged() -> None:
    backend = _platform.PosixPlatform()
    assert backend.name == "posix"
    assert backend.is_windows is False
    assert backend.resolve_shell() == "/bin/sh"
    assert backend.key_permission_detail == "key must be mode 0600"


def test_windows_shell_resolution_refuses_cmd_and_reports_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _platform.WindowsPlatform()
    monkeypatch.delenv("HERMES_GATE_SHELL", raising=False)
    with pytest.raises(ContractError) as exc:
        backend.resolve_shell({"PATH": ""})
    assert exc.value.code == "POSIX_SHELL_MISSING"
    assert "HERMES_GATE_SHELL" in exc.value.detail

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


def test_windows_supervision_drains_streams_and_kills_the_job_on_timeout(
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
    assert timed_job.assigned[0].poll() is not None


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
    monkeypatch.setenv("HERMES_GATE_SHELL", str(absent))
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
    assert job.closed is False

    monkeypatch.setenv("HERMES_GATE_SHELL", sys.executable)

    def refuse_to_start(args: object, **kwargs: object) -> object:
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(_platform.subprocess, "Popen", refuse_to_start)
    with pytest.raises(ContractError) as spawn_exc:
        _platform.WindowsPlatform().supervise(
            "true",
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")},
            out_path=tmp_path / "spawn-out.log",
            err_path=tmp_path / "spawn-err.log",
            timeout=5,
            grace_seconds=0.5,
            max_capture_bytes=4096,
        )
    assert spawn_exc.value.code == "POSIX_SHELL_MISSING"
    assert job.closed is True


def test_windows_supervision_fails_closed_when_the_job_cannot_hold_the_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class RejectingJob:
        closed = False

        def assign(self, proc: Any) -> None:
            raise OSError(5, "Access is denied")

        def close(self) -> None:
            self.closed = True

    job = RejectingJob()
    monkeypatch.setattr(_platform, "_create_windows_job", lambda: job)
    monkeypatch.setenv("HERMES_GATE_SHELL", sys.executable)
    with pytest.raises(ContractError) as exc:
        _platform.WindowsPlatform().supervise(
            "raise SystemExit(0)",
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")},
            out_path=tmp_path / "out.log",
            err_path=tmp_path / "err.log",
            timeout=5,
            grace_seconds=0.5,
            max_capture_bytes=4096,
        )
    assert exc.value.code == "PLATFORM_UNSUPPORTED"
    assert job.closed is True


def test_validate_key_accepts_a_windows_private_acl_and_fails_closed_when_unverifiable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key_path = tmp_path / "receipt.key"
    key_path.write_bytes(b"k" * 32)
    key_path.chmod(0o666)
    backend = _platform.WindowsPlatform()
    monkeypatch.setattr(_platform, "current", lambda: backend)
    monkeypatch.setattr(_platform, "_windows_acl_is_private", lambda path: True)
    assert receipt_store.validate_key(key_path) == b"k" * 32

    def unverifiable(path: Path) -> bool:
        raise OSError("GetNamedSecurityInfoW failed")

    monkeypatch.setattr(_platform, "_windows_acl_is_private", unverifiable)
    assert backend.key_permissions_ok(key_path) is False
    with pytest.raises(ContractError) as exc:
        receipt_store.validate_key(key_path)
    assert exc.value.code == "RECEIPT_KEY_UNAVAILABLE"


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups; the Job Object path is covered above")
def test_timed_out_preset_kills_its_process_group_on_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_platform, "current", lambda: _platform.PosixPlatform())
    pid_file = tmp_path / "grandchild.pid"
    command = f"sh -c 'sleep 30 & echo $! > {pid_file}; wait'"
    exit_code, timed_out = _platform.supervise(
        command,
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "")},
        out_path=tmp_path / "out.log",
        err_path=tmp_path / "err.log",
        timeout=0.3,
        grace_seconds=0.3,
        max_capture_bytes=4096,
    )
    assert (exit_code, timed_out) == (124, True)
    assert pid_file.is_file()
    grandchild = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.02)
    assert alive is False


def test_loosen_key_widens_the_acl_on_windows_and_the_mode_on_posix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key_path = tmp_path / "receipt.key"
    key_path.write_bytes(b"k" * 32)
    key_path.chmod(0o600)

    recorded: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(support, "IS_WINDOWS", True)
    monkeypatch.setattr(support.subprocess, "run", fake_run)
    support.loosen_key(key_path)
    assert recorded == [["icacls", str(key_path), "/grant", "*S-1-1-0:(R)"]]
    # Windows' chmod only toggles the read-only bit, so it is not what loosens the key.
    expected_mode = 0o666 if os.name == "nt" else 0o600
    assert stat.S_IMODE(key_path.stat().st_mode) == expected_mode

    monkeypatch.setattr(support, "IS_WINDOWS", False)
    support.loosen_key(key_path)
    expected_mode = 0o666 if os.name == "nt" else 0o644
    assert stat.S_IMODE(key_path.stat().st_mode) == expected_mode
    assert len(recorded) == 1


def test_make_key_sets_a_private_windows_acl_when_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("USERDOMAIN", "DOMAIN")
    monkeypatch.setenv("USERNAME", "user")
    monkeypatch.setattr(support, "IS_WINDOWS", True)
    recorded: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(support.subprocess, "run", fake_run)
    monkeypatch.setattr(_platform, "key_permissions_ok", lambda path: True)
    key_path = tmp_path / "receipt.key"
    key = support.make_key(key_path)
    principal = "DOMAIN\\user"
    assert len(key) == 32
    assert key_path.read_bytes() == key
    assert recorded == [
        ["icacls", str(key_path), "/grant:r", f"{principal}:(F)"],
        ["icacls", str(key_path), "/inheritance:r"],
        ["icacls", str(key_path), "/remove:g", "*S-1-3-4"],
        ["icacls", str(key_path), "/setowner", principal],
    ]


def test_runner_module_exposes_the_platform_seam() -> None:
    assert runner._platform is _platform
