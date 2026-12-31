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
