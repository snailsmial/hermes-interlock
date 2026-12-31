"""Host platform seam: POSIX process groups and Windows Job Objects / ACLs.

Modules in this repository may not import one another, so this is a local copy
of the shell, process-tree and key-permission rules chosen for ``worktree-gate``
(GH #21); ``tests/test_platform_contract.py`` pins both copies to one contract.
"""

from __future__ import annotations

import os
import stat
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import IO, Any

from .errors import ContractError

TIMEOUT_EXIT_CODE = 124
CHUNK_BYTES = 64 * 1024
LOCK_POLL_SECONDS = 0.05
SHELL_ENV = "HERMES_GATE_SHELL"

#: Byte offset of the Windows mandatory lock; owner text stays at offset 0.
_WINDOWS_LOCK_OFFSET = 1 << 16
_WINDOWS_OWNER_SLOT = 512

_WINDOWS_SHELL_REJECT = frozenset({"cmd", "cmd.exe", "command.com", "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_WINDOWS_WSL_DIRECTORIES = frozenset({"system32", "sysnative", "windowsapps"})
_WINDOWS_GIT_SHELLS = (
    ("Git", "bin", "bash.exe"),
    ("Git", "usr", "bin", "sh.exe"),
    ("Programs", "Git", "bin", "bash.exe"),
)


def _windows_shell_allowed(candidate: Path) -> bool:
    name = candidate.name.lower()
    if name in _WINDOWS_SHELL_REJECT:
        return False
    # security: System32/Sysnative/WindowsApps bash.exe launches WSL, not a POSIX shell for the host
    return not (name == "bash.exe" and candidate.parent.name.lower() in _WINDOWS_WSL_DIRECTORIES)


def _windows_bare_shell_name(configured: str) -> bool:
    return not any(separator in configured for separator in ("/", "\\"))


def _windows_path_candidates(name: str, path_value: str) -> list[Path]:
    names = [name]
    # platform: native Windows resolves bare names through PATHEXT; only .exe is a POSIX shell
    if not name.lower().endswith(".exe"):
        names.append(f"{name}.exe")
    candidates: list[Path] = []
    for raw in path_value.split(os.pathsep):
        entry = raw.strip().strip('"')
        if not entry or not Path(entry).is_absolute():
            continue
        for candidate_name in names:
            candidate = Path(entry) / candidate_name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                candidates.append(candidate)
    return candidates


class PosixPlatform:
    """POSIX host: /bin/sh, process groups and mode 0600 keys."""

    name = "posix"
    is_windows = False
    key_permission_detail = "key must be mode 0600"

    def resolve_shell(self, env: Mapping[str, str] | None = None) -> str:
        return "/bin/sh"

    def key_permissions_ok(self, path: Path) -> bool:
        try:
            return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
        except OSError:
            return False

    def lock_exclusive(self, fd: int, *, timeout: float, path: Path) -> None:
        """Block until an exclusive lock on ``fd`` is held, or fail with LOCK_TIMEOUT."""
        import fcntl

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ContractError("LOCK_TIMEOUT", f"timed out waiting for lock {path}") from None
                time.sleep(LOCK_POLL_SECONDS)

    def write_lock_owner(self, fd: int, text: str) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, text.encode("utf-8")[:1024])
        os.fsync(fd)

    def unlock(self, fd: int) -> None:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)

    def supervise(
        self,
        command: str,
        *,
        cwd: Path,
        env: Mapping[str, str],
        out_path: Path,
        err_path: Path,
        timeout: float | None,
        grace_seconds: float,
        max_capture_bytes: int,
    ) -> tuple[int, bool]:
        """Run ``command`` in its own session; return ``(exit_code, timed_out)``."""
        import selectors
        import signal

        shell = self.resolve_shell()
        try:
            proc = subprocess.Popen(
                [shell, "-c", command],
                cwd=str(cwd),
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise ContractError("POSIX_SHELL_MISSING", f"{shell}: {exc}") from exc
        assert proc.stdout is not None and proc.stderr is not None
        pipes = (proc.stdout, proc.stderr)
        timed_out = False
        killed = False
        exit_code = TIMEOUT_EXIT_CODE
        with ExitStack() as stack:
            sel = stack.enter_context(selectors.DefaultSelector())
            for pipe, sink_path in zip(pipes, (out_path, err_path), strict=True):
                os.set_blocking(pipe.fileno(), False)
                handle = stack.enter_context(sink_path.open("wb"))
                sel.register(pipe, selectors.EVENT_READ, data=_StreamSink(pipe=pipe, handle=handle))
            try:
                deadline = None if timeout is None else time.monotonic() + max(float(timeout), 0.0)
                timed_out, rc = _drain_until(sel, max_capture_bytes, deadline, proc)
                if timed_out:
                    _kill_group(proc.pid, signal.SIGTERM)
                    grace_deadline = time.monotonic() + max(float(grace_seconds), 0.0)
                    _, rc = _drain_until(sel, max_capture_bytes, grace_deadline, proc)
                    if rc is None:
                        _kill_group(proc.pid, signal.SIGKILL)
                        killed = True
                        try:
                            proc.wait(timeout=grace_seconds)
                        except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL to the group always lands
                            pass
                    exit_code = TIMEOUT_EXIT_CODE
                else:
                    assert rc is not None
                    exit_code = int(rc)
                # orphans outside the pgid (e.g. setsid) are dropped when the grace window expires
                if not killed and sel.get_map():
                    _drain_until(sel, max_capture_bytes, time.monotonic() + max(float(grace_seconds), 0.0))
                if sel.get_map():
                    _kill_group(proc.pid, signal.SIGKILL)
                    _drain_until(sel, max_capture_bytes, time.monotonic() + max(float(grace_seconds), 0.0))
            finally:
                if proc.poll() is None:  # pragma: no cover - defensive reap on unexpected interrupt
                    _kill_group(proc.pid, signal.SIGKILL)
                    proc.wait()
                for pipe in pipes:
                    try:
                        if not pipe.closed and pipe.fileno() in sel.get_map():
                            sel.unregister(pipe)
                    except (KeyError, ValueError):
                        pass
                    try:
                        pipe.close()
                    except OSError:  # pragma: no cover - closing twice is harmless
                        pass
        return exit_code, timed_out


class _StreamSink:
    def __init__(self, pipe: IO[bytes], handle: IO[bytes]) -> None:
        self.pipe = pipe
        self.handle = handle
        self.written = 0


def _drain_once(selector: Any, limit: int, select_timeout: float | None) -> None:
    for key, _ in selector.select(select_timeout):
        state: _StreamSink = key.data
        fd = key.fd
        while True:
            try:
                chunk = os.read(fd, CHUNK_BYTES)
            except BlockingIOError:
                break
            except OSError:
                chunk = b""
            if not chunk:
                selector.unregister(state.pipe)
                break
            room = limit - state.written
            if room > 0:
                state.handle.write(chunk[:room])
                state.written += min(len(chunk), room)


def _drain_until(
    selector: Any,
    limit: int,
    deadline: float | None,
    proc: subprocess.Popen[bytes] | None = None,
) -> tuple[bool, int | None]:
    while True:
        if proc is not None:
            rc = proc.poll()
            if rc is not None:
                if selector.get_map():
                    _drain_once(selector, limit, 0.0)
                return False, rc
        elif not selector.get_map():
            return False, None

        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return True, proc.poll() if proc is not None else None

        if selector.get_map():
            wait = remaining if proc is None else 0.05 if remaining is None else min(remaining, 0.05)
            _drain_once(selector, limit, wait)
        else:
            assert proc is not None
            try:
                return False, proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                return True, None


def _kill_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _drain_pipe_thread(pipe: Any, handle: IO[bytes], limit: int) -> None:
    written = 0
    read = getattr(pipe, "read1", pipe.read)
    try:
        while True:
            chunk = read(CHUNK_BYTES)
            if not chunk:
                break
            room = limit - written
            if room > 0:
                handle.write(chunk[:room])
                written += min(len(chunk), room)
    except (OSError, ValueError):
        pass


def _join_drain_threads(threads: list[threading.Thread], pipes: list[Any], job: Any, grace_seconds: float) -> None:
    deadline = time.monotonic() + max(float(grace_seconds), 0.0)
    for thread in threads:
        thread.join(timeout=max(deadline - time.monotonic(), 0.0))
    if any(thread.is_alive() for thread in threads):
        job.close()
        for pipe in pipes:
            try:
                pipe.close()
            except OSError:
                pass
        for thread in threads:
            thread.join(timeout=max(float(grace_seconds), 0.0))


class _WindowsJob:
    """One Windows Job Object whose last handle close kills every process in it."""

    def __init__(self, handle: Any, *, close_handle: Any, assign_process: Any, get_last_error: Any) -> None:
        self._handle = handle
        self._close_handle = close_handle
        self._assign_process = assign_process
        self._get_last_error = get_last_error

    def assign(self, proc: Any) -> None:
        if not self._handle:
            raise OSError(22, "job object already closed")
        try:
            process_handle = int(proc._handle)
        except (AttributeError, TypeError, ValueError) as exc:
            raise OSError(22, f"process has no Windows handle: {exc}") from exc
        if not self._assign_process(self._handle, process_handle):
            error = self._get_last_error()
            raise OSError(error, f"AssignProcessToJobObject failed ({error})")

    def close(self) -> None:
        handle = self._handle
        self._handle = None
        if handle:
            try:
                self._close_handle(handle)
            except OSError:  # pragma: no cover - closing twice is harmless
                pass


def _create_windows_job() -> _WindowsJob:
    try:
        import ctypes
        from ctypes import wintypes

        class IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimitInformation),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            error = ctypes.get_last_error()
            raise OSError(error, f"CreateJobObjectW failed ({error})")
        job = _WindowsJob(
            handle,
            close_handle=kernel32.CloseHandle,
            assign_process=kernel32.AssignProcessToJobObject,
            get_last_error=ctypes.get_last_error,
        )
        info = ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle,
            9,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            error = ctypes.get_last_error()
            job.close()
            raise OSError(error, f"SetInformationJobObject failed ({error})")
        return job
    except Exception as exc:  # noqa: BLE001 - any ctypes/Job Object failure is a contract error
        try:
            if "job" in locals():
                job.close()
        except Exception:  # noqa: BLE001
            pass
        raise ContractError("PLATFORM_UNSUPPORTED", f"cannot create a Windows Job Object: {exc}") from exc


class WindowsPlatform:
    """Windows host: resolved POSIX shell, Job Objects and private-DACL keys."""

    name = "windows"
    is_windows = True
    key_permission_detail = "key ACL must be private to the current user or cannot be verified"

    def resolve_shell(self, env: Mapping[str, str] | None = None) -> str:
        source = os.environ if env is None else env
        path = source.get("PATH", "")
        configured = (source.get(SHELL_ENV) or "").strip()
        if configured:
            if not _windows_bare_shell_name(configured):
                candidate = Path(configured).expanduser()
                if not candidate.is_absolute() or not candidate.is_file():
                    raise ContractError("POSIX_SHELL_MISSING", f"{SHELL_ENV}={configured!r} is not an executable file")
                if not _windows_shell_allowed(candidate):
                    raise ContractError("POSIX_SHELL_MISSING", f"{SHELL_ENV}={configured!r} is not a POSIX shell")
                return str(candidate)
            candidates = _windows_path_candidates(configured, path)
            for candidate in candidates:
                if _windows_shell_allowed(candidate):
                    return str(candidate)
            detail = "is not a POSIX shell" if candidates else "is not an executable file"
            raise ContractError("POSIX_SHELL_MISSING", f"{SHELL_ENV}={configured!r} {detail}")
        roots = [source.get(name) for name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "LOCALAPPDATA")]
        for root in roots:
            if not root:
                continue
            base = Path(str(root).strip().strip('"'))
            if not base.is_absolute():
                continue
            for relative in _WINDOWS_GIT_SHELLS:
                candidate = base.joinpath(*relative)
                if candidate.is_file() and _windows_shell_allowed(candidate):
                    return str(candidate)
        for name in ("sh.exe", "bash.exe"):
            for candidate in _windows_path_candidates(name, path):
                if _windows_shell_allowed(candidate):
                    return str(candidate)
        raise ContractError(
            "POSIX_SHELL_MISSING",
            "no POSIX shell found; install Git for Windows or set HERMES_GATE_SHELL to sh.exe/bash.exe",
        )

    def key_permissions_ok(self, path: Path) -> bool:
        try:
            return bool(_windows_acl_is_private(path))
        except Exception:  # noqa: BLE001 - unverifiable ACL must fail closed
            return False

    def lock_exclusive(self, fd: int, *, timeout: float, path: Path) -> None:
        """Block until an exclusive byte-range lock is held, or fail with LOCK_TIMEOUT."""
        import msvcrt

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise ContractError("LOCK_TIMEOUT", f"timed out waiting for lock {path}") from None
                time.sleep(LOCK_POLL_SECONDS)

    def write_lock_owner(self, fd: int, text: str) -> None:
        data = text.encode("utf-8")[:_WINDOWS_OWNER_SLOT]
        data = data.ljust(_WINDOWS_OWNER_SLOT, b" ")
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]

    def unlock(self, fd: int) -> None:
        import msvcrt

        os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    def supervise(
        self,
        command: str,
        *,
        cwd: Path,
        env: Mapping[str, str],
        out_path: Path,
        err_path: Path,
        timeout: float | None,
        grace_seconds: float,
        max_capture_bytes: int,
    ) -> tuple[int, bool]:
        """Run ``command`` inside a kill-on-close Job Object; return ``(exit_code, timed_out)``."""
        shell = self.resolve_shell()
        job = _create_windows_job()
        proc: subprocess.Popen[bytes] | None = None
        pipes: list[Any] = []
        threads: list[threading.Thread] = []
        try:
            try:
                proc = subprocess.Popen(
                    [shell, "-c", command],
                    cwd=str(cwd),
                    env=dict(env),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
            except OSError as exc:
                job.close()
                raise ContractError("POSIX_SHELL_MISSING", f"{shell}: {exc}") from exc
            try:
                job.assign(proc)
            except OSError as exc:
                proc.kill()
                proc.wait()
                job.close()
                raise ContractError("PLATFORM_UNSUPPORTED", f"cannot place preset in a Job Object: {exc}") from exc
            assert proc.stdout is not None and proc.stderr is not None
            pipes = [proc.stdout, proc.stderr]
            with ExitStack() as stack:
                for pipe, sink_path in zip(pipes, (Path(out_path), Path(err_path)), strict=True):
                    handle = stack.enter_context(sink_path.open("wb"))
                    thread = threading.Thread(
                        target=_drain_pipe_thread,
                        args=(pipe, handle, max_capture_bytes),
                        daemon=True,
                        name=f"batch-integrate-drain-{sink_path.name}",
                    )
                    thread.start()
                    threads.append(thread)
                started = time.monotonic()
                deadline = None if timeout is None else started + max(float(timeout), 0.0)
                timed_out = False
                exit_code = TIMEOUT_EXIT_CODE
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        exit_code = int(rc)
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        timed_out = True
                        break
                    time.sleep(LOCK_POLL_SECONDS)
                if timed_out:
                    # Closing the last job handle kills every process in the job (kill-on-close).
                    job.close()
                    try:
                        proc.wait(timeout=max(float(grace_seconds), 0.0))
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    exit_code = TIMEOUT_EXIT_CODE
                _join_drain_threads(threads, pipes, job, grace_seconds)
            return exit_code, timed_out
        finally:
            job.close()
            for pipe in pipes:
                try:
                    pipe.close()
                except OSError:
                    pass
            if proc is not None and proc.poll() is None:  # pragma: no cover - defensive reap
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass


def _windows_current_user_sid(advapi32: Any, kernel32: Any, ctypes: Any, wintypes: Any) -> tuple[Any, int]:
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class TokenUser(ctypes.Structure):
        _fields_ = [("User", SidAndAttributes)]

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token.value, 1, None, 0, ctypes.byref(needed))  # TokenUser
        if not needed.value:
            raise OSError(ctypes.get_last_error(), "GetTokenInformation size failed")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token.value, 1, ctypes.cast(buffer, ctypes.c_void_p), needed.value, ctypes.byref(needed)
        ):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
        user = ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents
        sid = user.User.Sid
        if not sid:
            raise OSError(0, "token user has no SID")
        return buffer, int(sid)
    finally:
        kernel32.CloseHandle(token.value)


def _windows_convert_sid(advapi32: Any, sid_text: str) -> int:
    import ctypes
    from ctypes import wintypes

    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    sid = ctypes.c_void_p()
    if not advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid)):
        raise OSError(ctypes.get_last_error(), f"ConvertStringSidToSidW({sid_text}) failed")
    return int(sid.value)


def _windows_acl_is_private(path: Path) -> bool:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class AclSizeInformation(ctypes.Structure):
        _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD), ("AclBytesFree", wintypes.DWORD)]

    class AceHeader(ctypes.Structure):
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", ctypes.c_uint16)]

    class AccessAllowedAce(ctypes.Structure):
        _fields_ = [("Header", AceHeader), ("Mask", wintypes.DWORD), ("SidStart", wintypes.DWORD)]

    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    sid_buffer, current_sid = _windows_current_user_sid(advapi32, kernel32, ctypes, wintypes)
    trusted = [current_sid]
    trusted_sids: list[int] = []
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    try:
        trusted_sids.append(_windows_convert_sid(advapi32, "S-1-5-18"))  # SYSTEM
        trusted_sids.append(_windows_convert_sid(advapi32, "S-1-5-32-544"))  # Administrators
        trusted.extend(trusted_sids)
        error = advapi32.GetNamedSecurityInfoW(
            str(path),
            1,  # SE_FILE_OBJECT
            0x00000001 | 0x00000004,  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if error != 0:
            raise OSError(error, f"GetNamedSecurityInfoW failed ({error})")
        if not owner.value or not dacl.value or not advapi32.EqualSid(owner.value, current_sid):
            return False
        info = AclSizeInformation()
        if not advapi32.GetAclInformation(dacl.value, ctypes.byref(info), ctypes.sizeof(info), 2):
            raise OSError(ctypes.get_last_error(), "GetAclInformation failed")
        if info.AceCount == 0:
            return False
        for index in range(info.AceCount):
            ace = ctypes.c_void_p()
            if not advapi32.GetAce(dacl.value, index, ctypes.byref(ace)):
                raise OSError(ctypes.get_last_error(), "GetAce failed")
            header = ctypes.cast(ace, ctypes.POINTER(AceHeader)).contents
            if header.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                return False
            ace_sid = int(ace.value) + AccessAllowedAce.SidStart.offset
            if not any(advapi32.EqualSid(ace_sid, sid) for sid in trusted):
                return False
        return True
    finally:
        if sd.value:
            kernel32.LocalFree(sd.value)
        for sid in trusted_sids:
            kernel32.LocalFree(sid)
        del sid_buffer


_POSIX_BACKEND = PosixPlatform()
_WINDOWS_BACKEND = WindowsPlatform()


def current() -> PosixPlatform | WindowsPlatform:
    """The host backend; tests inject a fake by patching ``current``."""
    return _WINDOWS_BACKEND if os.name == "nt" else _POSIX_BACKEND


def resolve_shell(env: Mapping[str, str] | None = None) -> str:
    return current().resolve_shell(env)


def key_permissions_ok(path: Path) -> bool:
    return current().key_permissions_ok(path)


def key_permission_detail() -> str:
    return getattr(current(), "key_permission_detail", "key must be private to the current user")


def lock_exclusive(fd: int, *, timeout: float, path: Path) -> None:
    return current().lock_exclusive(fd, timeout=timeout, path=path)


def write_lock_owner(fd: int, text: str) -> None:
    return current().write_lock_owner(fd, text)


def unlock(fd: int) -> None:
    return current().unlock(fd)


def supervise(
    command: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
    out_path: Path,
    err_path: Path,
    timeout: float | None,
    grace_seconds: float,
    max_capture_bytes: int,
) -> tuple[int, bool]:
    return current().supervise(
        command,
        cwd=cwd,
        env=env,
        out_path=out_path,
        err_path=err_path,
        timeout=timeout,
        grace_seconds=grace_seconds,
        max_capture_bytes=max_capture_bytes,
    )
