"""Cross-module contract for the host platform seam each plugin carries locally.

Modules may not import one another, so the shell, process-tree and key-permission
rules are duplicated in each module's own ``_platform.py``. This test pins every
copy that ships in the repo to the same rules, so the copies cannot drift apart.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL_ENV = "HERMES_GATE_SHELL"
REJECTED_SHELLS = ("cmd", "cmd.exe", "command.com", "powershell", "powershell.exe", "pwsh", "pwsh.exe")


def _seam_modules() -> list[tuple[str, str]]:
    modules = [("batch-integrate", "batch_integrate")]
    if (ROOT / "worktree-gate" / "worktree_gate" / "_platform.py").is_file():
        modules.append(("worktree-gate", "worktree_gate"))
    return modules


def _load(module: str, package: str) -> tuple[object, object]:
    root = str(ROOT / module)
    if root not in sys.path:
        sys.path.insert(0, root)
    platform = importlib.import_module(f"{package}._platform")
    errors = importlib.import_module(f"{package}.errors")
    return platform, errors


@pytest.mark.parametrize(("module", "package"), _seam_modules())
def test_the_platform_seam_carries_the_shared_shell_and_key_rules(
    module: str, package: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, errors = _load(module, package)

    assert platform.SHELL_ENV == SHELL_ENV
    assert platform.TIMEOUT_EXIT_CODE == 124
    assert errors.ERROR_TABLE["POSIX_SHELL_MISSING"]
    assert errors.ERROR_TABLE["PLATFORM_UNSUPPORTED"]
    for name in ("current", "resolve_shell", "supervise", "key_permissions_ok"):
        assert callable(getattr(platform, name)), f"{module} _platform.{name}"

    assert platform.current().name == ("windows" if os.name == "nt" else "posix")

    posix = platform.PosixPlatform()
    assert posix.is_windows is False
    assert posix.resolve_shell() == "/bin/sh"
    assert posix.key_permission_detail == "key must be mode 0600"
    key = tmp_path / "posix.key"
    key.write_bytes(b"k" * 32)
    if os.name != "nt":
        key.chmod(0o600)
        assert posix.key_permissions_ok(key) is True
        key.chmod(0o644)
        assert posix.key_permissions_ok(key) is False

    windows = platform.WindowsPlatform()
    assert windows.is_windows is True
    monkeypatch.delenv(SHELL_ENV, raising=False)
    with pytest.raises(errors.ContractError) as missing:
        windows.resolve_shell({"PATH": ""})
    assert missing.value.code == "POSIX_SHELL_MISSING"
    assert SHELL_ENV in missing.value.detail

    for index, name in enumerate(REJECTED_SHELLS):
        candidate = tmp_path / f"rejected-{index}" / name
        candidate.parent.mkdir()
        candidate.write_text("", encoding="utf-8")
        with pytest.raises(errors.ContractError) as refused:
            windows.resolve_shell({"PATH": "", SHELL_ENV: str(candidate)})
        assert refused.value.code == "POSIX_SHELL_MISSING"

    shell = tmp_path / "configured" / "bash.exe"
    shell.parent.mkdir()
    shell.write_text("", encoding="utf-8")
    assert windows.resolve_shell({"PATH": "", SHELL_ENV: str(shell)}) == str(shell)

    git_bash = tmp_path / "gitroot" / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.write_text("", encoding="utf-8")
    assert windows.resolve_shell({"PATH": "", "ProgramFiles": str(tmp_path / "gitroot")}) == str(git_bash)

    on_path = tmp_path / "pathbin" / "sh.exe"
    on_path.parent.mkdir()
    on_path.write_text("", encoding="utf-8")
    on_path.chmod(0o755)
    assert windows.resolve_shell({"PATH": str(on_path.parent)}) == str(on_path)

    monkeypatch.setattr(platform, "_windows_acl_is_private", lambda path: True)
    assert windows.key_permissions_ok(key) is True
    monkeypatch.setattr(platform, "_windows_acl_is_private", lambda path: False)
    assert windows.key_permissions_ok(key) is False

    def unverifiable(path: Path) -> bool:
        raise OSError("GetNamedSecurityInfoW failed")

    monkeypatch.setattr(platform, "_windows_acl_is_private", unverifiable)
    assert windows.key_permissions_ok(key) is False


def _executable_shell(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(("module", "package"), _seam_modules())
def test_windows_shell_selection_prefers_git_rejects_wsl_and_ignores_cwd(
    module: str, package: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, errors = _load(module, package)
    backend = platform.WindowsPlatform()
    git_bash = _executable_shell(tmp_path / "gitroot" / "Git" / "bin" / "bash.exe")
    wsl_bash = _executable_shell(tmp_path / "Windows" / "System32" / "bash.exe")
    path_sh = _executable_shell(tmp_path / "pathbin" / "sh.exe")
    env = {
        "ProgramFiles": str(tmp_path / "gitroot"),
        "PATH": os.pathsep.join([str(wsl_bash.parent), str(path_sh.parent)]),
    }
    assert backend.resolve_shell(env) == str(git_bash)

    for directory in ("Sysnative", "WindowsApps"):
        candidate = _executable_shell(tmp_path / directory / "bash.exe")
        with pytest.raises(errors.ContractError) as refused:
            backend.resolve_shell({"PATH": str(candidate.parent)})
        assert refused.value.code == "POSIX_SHELL_MISSING"

    checkout = tmp_path / "checkout"
    _executable_shell(checkout / "sh.exe")
    monkeypatch.chdir(checkout)
    with pytest.raises(errors.ContractError) as relative_path:
        backend.resolve_shell({"PATH": "."})
    assert relative_path.value.code == "POSIX_SHELL_MISSING"
    with pytest.raises(errors.ContractError) as current_directory:
        backend.resolve_shell({"PATH": ".", SHELL_ENV: "sh.exe"})
    assert current_directory.value.code == "POSIX_SHELL_MISSING"

    bash_exe = _executable_shell(tmp_path / "bashbin" / "bash.exe")
    assert backend.resolve_shell({"PATH": str(bash_exe.parent), SHELL_ENV: "bash"}) == str(bash_exe)

    monkeypatch.chdir(tmp_path)
    with pytest.raises(errors.ContractError) as relative_root:
        backend.resolve_shell({"PATH": "", "ProgramFiles": "gitroot"})
    assert relative_root.value.code == "POSIX_SHELL_MISSING"


def test_windows_lock_layout_matches_across_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate_platform, _ = _load("worktree-gate", "worktree_gate")
    integrate_platform, _ = _load("batch-integrate", "batch_integrate")

    assert integrate_platform._WINDOWS_LOCK_OFFSET == gate_platform._WINDOWS_LOCK_OFFSET
    assert integrate_platform._WINDOWS_OWNER_SLOT == gate_platform._WINDOWS_OWNER_SLOT

    calls: list[tuple[str, int, int, int]] = []
    lock_file = tmp_path / "verify.lock"
    lock_file.write_bytes(b"")

    class _FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        @staticmethod
        def locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append(("locking", os.lseek(fd, 0, os.SEEK_CUR), mode, nbytes))

    monkeypatch.setitem(sys.modules, "msvcrt", _FakeMsvcrt)
    offset = gate_platform._WINDOWS_LOCK_OFFSET
    slot = gate_platform._WINDOWS_OWNER_SLOT

    for name, module in (("gate", gate_platform), ("integrate", integrate_platform)):
        backend = module.WindowsPlatform()
        calls.clear()
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_file, flags, 0o600)
        try:
            kwargs = {"timeout": 0.1, "path": lock_file}
            if name == "gate":
                kwargs["what"] = "verify demo/t1"
            backend.lock_exclusive(fd, **kwargs)
            backend.write_lock_owner(fd, f"123 {name}\n")
            owner_size = os.fstat(fd).st_size
            backend.unlock(fd)
        finally:
            os.close(fd)
        assert calls == [
            ("locking", offset, _FakeMsvcrt.LK_NBLCK, 1),
            ("locking", offset, _FakeMsvcrt.LK_UNLCK, 1),
        ], name
        assert owner_size == slot, name
        raw = lock_file.read_bytes()
        assert len(raw) == slot
        assert raw.startswith(f"123 {name}\n".encode())


@pytest.mark.parametrize(
    ("holder", "contender"),
    [
        (("worktree-gate", "worktree_gate"), ("batch-integrate", "batch_integrate")),
        (("batch-integrate", "batch_integrate"), ("worktree-gate", "worktree_gate")),
    ],
)
def test_shared_verify_lock_excludes_across_plugins(
    holder: tuple[str, str], contender: tuple[str, str], tmp_path: Path
) -> None:
    import subprocess

    lock_file = tmp_path / "verify.lock"
    holder_script = (
        "import os, sys; from pathlib import Path; "
        "sys.path.insert(0, sys.argv[1]); "
        "mod = __import__(sys.argv[2] + '._platform', fromlist=['current']); "
        "path = Path(sys.argv[3]); "
        "fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0), 0o600); "
        "kw = {'timeout': 2.0, 'path': path}; "
        "kw.update({'what': 'holder'} if sys.argv[2] == 'worktree_gate' else {}); "
        "mod.current().lock_exclusive(fd, **kw); "
        "mod.current().write_lock_owner(fd, f'{os.getpid()} holder\\n'); "
        "sys.stdout.write('locked\\n'); sys.stdout.flush(); "
        "sys.stdin.read(); "
        "mod.current().unlock(fd); os.close(fd)"
    )
    contender_script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "mod = __import__(sys.argv[2] + '._platform', fromlist=['current'])\n"
        "errs = __import__(sys.argv[2] + '.errors', fromlist=['ContractError'])\n"
        "path = Path(sys.argv[3])\n"
        "fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0), 0o600)\n"
        "kw = {'timeout': 0.15, 'path': path}\n"
        "if sys.argv[2] == 'worktree_gate':\n"
        "    kw['what'] = 'contender'\n"
        "try:\n"
        "    mod.current().lock_exclusive(fd, **kw)\n"
        "except errs.ContractError as exc:\n"
        "    print(exc.code); sys.exit(0 if exc.code == 'LOCK_TIMEOUT' else 2)\n"
        "else:\n"
        "    mod.current().unlock(fd); print('ACQUIRED'); sys.exit(1)\n"
        "finally:\n"
        "    os.close(fd)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(ROOT / holder[0]), holder[1], str(lock_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "locked", proc.stderr.read() if proc.stderr else ""
        try_lock = subprocess.run(
            [sys.executable, "-c", contender_script, str(ROOT / contender[0]), contender[1], str(lock_file)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert try_lock.returncode == 0, (try_lock.stdout, try_lock.stderr)
        assert try_lock.stdout.strip() == "LOCK_TIMEOUT"
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
