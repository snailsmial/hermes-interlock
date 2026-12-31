"""Host platform seam: POSIX flock/termios/killpg and Windows msvcrt/Job Objects.

Only portable modules are imported at module load. POSIX hosts keep
``fcntl.flock`` for the verification queue and ``/bin/sh`` process-group
supervision with ``killpg``; native Windows uses ``msvcrt.locking`` byte ranges
(away from the lock-owner text), reader threads plus a Job Object with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` for preset supervision, a resolved POSIX
shell, ``CONIN$``/``CONOUT$`` with ``msvcrt`` for merge attestation, and DACL
checks for the receipt key. Every platform-only stdlib module is imported
lazily so importing this package on Windows never raises ``ImportError``.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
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
CREATE_SUSPENDED = 0x00000004

ATTESTATION_TTY_POSIX = "/dev/tty"
ATTESTATION_TTY_WINDOWS = "CONIN$/CONOUT$"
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

_TTY_REFUSAL_DETAIL = (
    "stdin/stdout are not a terminal, so no human can attest here; run approve-merge from an "
    "interactive shell (an agent cannot approve a merge)"
)


class _PosixAttestationTty:
    """The operator's controlling terminal, opened so an agent's stdin cannot answer."""

    label = ATTESTATION_TTY_POSIX

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def write(self, text: str) -> None:
        os.write(self._fd, text.encode("utf-8"))

    def read_line(self, timeout: float) -> str:
        import select

        ready, _, _ = select.select([self._fd], [], [], timeout)
        if not ready:
            raise ContractError("ATTESTATION_FAILED", f"no answer on {self.label} within {timeout:g}s")
        return os.read(self._fd, 256).decode("utf-8", "replace").strip()

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:  # pragma: no cover - already closed
            pass


class _WindowsAttestationTty:
    """Windows console attestation over ``CONIN$``/``CONOUT$`` with ``msvcrt`` reads."""

    label = ATTESTATION_TTY_WINDOWS

    def __init__(self, in_fd: int, out_fd: int) -> None:
        self._in_fd = in_fd
        self._out_fd = out_fd

    def write(self, text: str) -> None:
        data = text.encode("utf-8")
        view = memoryview(data)
        while view:
            view = view[os.write(self._out_fd, view) :]

    def read_line(self, timeout: float) -> str:
        msvcrt = _load_msvcrt()
        deadline = time.monotonic() + max(float(timeout), 0.0)
        chars: list[str] = []
        while True:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    return "".join(chars).strip()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if ch in ("\b", "\x7f"):
                    if chars:
                        chars.pop()
                    continue
                if ch == "\x03":
                    return ""
                chars.append(ch)
                continue
            if time.monotonic() >= deadline:
                raise ContractError("ATTESTATION_FAILED", f"no answer on {self.label} within {timeout:g}s")
            time.sleep(LOCK_POLL_SECONDS)

    def close(self) -> None:
        for fd in (self._in_fd, self._out_fd):
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - already closed
                pass


def _open_windows_console() -> tuple[int, int]:
    flags = getattr(os, "O_BINARY", 0)
    in_fd = os.open("CONIN$", os.O_RDONLY | flags)
    try:
        out_fd = os.open("CONOUT$", os.O_WRONLY | flags)
    except OSError:
        os.close(in_fd)
        raise
    return in_fd, out_fd


def _load_msvcrt() -> Any:
    """Import ``msvcrt`` lazily; tests on POSIX replace this to exercise Windows logic."""
    try:
        import msvcrt
    except ImportError as exc:  # pragma: no cover - only on non-Windows hosts
        raise ContractError("PLATFORM_UNSUPPORTED", "Windows locks need the msvcrt module") from exc

    return msvcrt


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
    """POSIX host: flock, /bin/sh process groups, /dev/tty and mode 0600 keys."""

    name = "posix"
    is_windows = False
    attestation_label = ATTESTATION_TTY_POSIX
    key_permission_detail = "key must be mode 0600"

    def resolve_shell(self, env: Mapping[str, str] | None = None) -> str:
        return "/bin/sh"

    def lock_exclusive(self, fd: int, *, timeout: float | None, path: Path, what: str) -> None:
        try:
            import fcntl
        except ImportError as exc:  # pragma: no cover - only on non-POSIX hosts
            raise ContractError("PLATFORM_UNSUPPORTED", "POSIX locks need the fcntl module") from exc

        if timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return
        deadline = time.monotonic() + max(float(timeout), 0.0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise ContractError("LOCK_TIMEOUT", f"{what} ({path})") from exc
                time.sleep(LOCK_POLL_SECONDS)

    def unlock(self, fd: int) -> None:
        try:
            import fcntl
        except ImportError as exc:  # pragma: no cover - only on non-POSIX hosts
            raise ContractError("PLATFORM_UNSUPPORTED", "POSIX locks need the fcntl module") from exc

        fcntl.flock(fd, fcntl.LOCK_UN)

    def write_lock_owner(self, fd: int, text: str) -> None:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, text.encode("utf-8"))

    def process_alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def key_permissions_ok(self, path: Path) -> bool:
        try:
            return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
        except OSError:
            return False

    def restrict_key(self, path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise ContractError("RECEIPT_KEY_UNAVAILABLE", f"{path}: {exc}") from exc

    def apply_staged_mode(self, fd: int, path: Path, mode: int) -> None:
        os.fchmod(fd, mode)

    def open_attestation_tty(self) -> _PosixAttestationTty:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ContractError("TTY_REQUIRED", _TTY_REFUSAL_DETAIL)
        try:
            flags = os.O_RDWR | getattr(os, "O_NOCTTY", 0)
            fd = os.open(ATTESTATION_TTY_POSIX, flags)
        except OSError as exc:
            raise ContractError("TTY_REQUIRED", f"{ATTESTATION_TTY_POSIX}: {exc}") from exc
        try:
            import termios
        except ImportError:  # pragma: no cover - POSIX hosts always have termios
            termios = None
        if termios is not None:
            try:
                termios.tcflush(fd, termios.TCIFLUSH)
            except termios.error:  # pragma: no cover - non-tty fd in tests
                pass
        return _PosixAttestationTty(fd)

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
                        try:
                            proc.wait(timeout=grace_seconds)
                        except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL to the group always lands
                            pass
                    exit_code = TIMEOUT_EXIT_CODE
                else:
                    assert rc is not None
                    exit_code = int(rc)
                # Always kill the process group once the leader is done, even when the
                # pipes are already closed: a same-pgid background child must not survive.
                # A child that called setsid() is outside the pgid and cannot be killed;
                # its pipes get one bounded drain window so it cannot wedge the lock.
                _kill_group(proc.pid, signal.SIGKILL)
                if sel.get_map():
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
    """Drain all immediately readable bytes up to ``limit`` per stream."""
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
    """Drain pipes until EOF or ``deadline``; when ``proc`` is set, stop when it exits or times out."""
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


def _resume_windows_process(proc: Any) -> None:
    """Resume a process created with ``CREATE_SUSPENDED`` after Job Object assignment."""
    if sys.platform != "win32":
        return  # POSIX test shims are never created suspended
    try:
        import ctypes
        from ctypes import wintypes

        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        status = ntdll.NtResumeProcess(wintypes.HANDLE(int(proc._handle)))
    except Exception as exc:  # noqa: BLE001 - resuming is required to run at all
        raise OSError(f"NtResumeProcess failed: {exc}") from exc
    if status != 0:
        raise OSError(f"NtResumeProcess failed with NTSTATUS {status:#x}")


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
            ctypes.sizeof(info),  # JobObjectExtendedLimitInformation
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
    """Windows host: msvcrt byte-range locks, Job Objects, CONIN$/CONOUT$ and DACLs."""

    name = "windows"
    is_windows = True
    attestation_label = ATTESTATION_TTY_WINDOWS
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

    def lock_exclusive(self, fd: int, *, timeout: float | None, path: Path, what: str) -> None:
        msvcrt = _load_msvcrt()
        deadline = None if timeout is None else time.monotonic() + max(float(timeout), 0.0)
        while True:
            os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if deadline is not None and time.monotonic() >= deadline:
                    raise ContractError("LOCK_TIMEOUT", f"{what} ({path})") from exc
                time.sleep(LOCK_POLL_SECONDS)

    def unlock(self, fd: int) -> None:
        msvcrt = _load_msvcrt()
        os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    def write_lock_owner(self, fd: int, text: str) -> None:
        data = text.encode("utf-8")[:_WINDOWS_OWNER_SLOT]
        data = data.ljust(_WINDOWS_OWNER_SLOT, b" ")
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]

    def process_alive(self, pid: int) -> bool:
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = wintypes.DWORD(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return False

    def key_permissions_ok(self, path: Path) -> bool:
        try:
            return bool(_windows_acl_is_private(path))
        except Exception:  # noqa: BLE001 - unverifiable ACL must fail closed
            return False

    def restrict_key(self, path: Path) -> None:
        try:
            _windows_acl_restrict(path)
        except Exception as exc:  # noqa: BLE001 - any ACL failure fails closed
            raise ContractError("RECEIPT_KEY_UNAVAILABLE", f"{path}: cannot set a private ACL ({exc})") from exc

    def apply_staged_mode(self, fd: int, path: Path, mode: int) -> None:
        # Windows only has os.fchmod from CPython 3.13, so apply the mode to the
        # staged path (Windows honours only the read-only attribute) and never
        # let a raw OSError escape as a traceback.
        try:
            os.chmod(path, mode)
        except OSError as exc:
            raise ContractError("MANIFEST_WRITE_FAILED", f"{path}: cannot set mode {mode:o}: {exc}") from exc

    def open_attestation_tty(self) -> _WindowsAttestationTty:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ContractError("TTY_REQUIRED", _TTY_REFUSAL_DETAIL)
        try:
            in_fd, out_fd = _open_windows_console()
        except OSError as exc:
            raise ContractError("TTY_REQUIRED", f"{ATTESTATION_TTY_WINDOWS}: {exc}") from exc
        return _WindowsAttestationTty(in_fd, out_fd)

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
        shell = self.resolve_shell()
        job = _create_windows_job()
        proc: subprocess.Popen[bytes] | None = None
        pipes: list[Any] = []
        threads: list[threading.Thread] = []
        suspended = False
        try:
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
                        creationflags=CREATE_SUSPENDED,
                    )
                    suspended = True
                except ValueError:
                    # POSIX-only tests exercise this backend with a real Popen, which
                    # rejects creationflags; real Windows always accepts the flag.
                    if sys.platform == "win32":
                        raise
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
            if suspended:
                try:
                    _resume_windows_process(proc)
                except OSError as exc:
                    proc.kill()
                    proc.wait()
                    job.close()
                    raise ContractError(
                        "PLATFORM_UNSUPPORTED",
                        f"cannot resume preset after Job Object assignment: {exc}",
                    ) from exc
            assert proc.stdout is not None and proc.stderr is not None
            pipes = [proc.stdout, proc.stderr]
            with ExitStack() as stack:
                for pipe, sink_path in zip(pipes, (Path(out_path), Path(err_path)), strict=True):
                    handle = stack.enter_context(sink_path.open("wb"))
                    thread = threading.Thread(
                        target=_drain_pipe_thread,
                        args=(pipe, handle, max_capture_bytes),
                        daemon=True,
                        name=f"worktree-gate-drain-{sink_path.name}",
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


def _windows_acl_restrict(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class Acl(ctypes.Structure):
        _fields_ = [
            ("AclRevision", ctypes.c_ubyte),
            ("Sbz1", ctypes.c_ubyte),
            ("AclSize", wintypes.WORD),
            ("AceCount", wintypes.WORD),
            ("Sbz2", wintypes.WORD),
        ]

    class AceHeader(ctypes.Structure):
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", ctypes.c_uint16)]

    class AccessAllowedAce(ctypes.Structure):
        _fields_ = [("Header", AceHeader), ("Mask", wintypes.DWORD), ("SidStart", wintypes.DWORD)]

    advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi32.GetLengthSid.restype = wintypes.DWORD
    advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    advapi32.InitializeAcl.restype = wintypes.BOOL
    advapi32.AddAccessAllowedAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    advapi32.AddAccessAllowedAce.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    sid_buffer, current_sid = _windows_current_user_sid(advapi32, kernel32, ctypes, wintypes)
    try:
        sid_length = advapi32.GetLengthSid(current_sid)
        acl_size = ctypes.sizeof(Acl) + ctypes.sizeof(AccessAllowedAce) - ctypes.sizeof(wintypes.DWORD) + sid_length
        acl = ctypes.create_string_buffer(acl_size)
        if not advapi32.InitializeAcl(ctypes.addressof(acl), acl_size, 2):
            raise OSError(ctypes.get_last_error(), "InitializeAcl failed")
        if not advapi32.AddAccessAllowedAce(ctypes.addressof(acl), 2, 0x001F01FF, current_sid):
            raise OSError(ctypes.get_last_error(), "AddAccessAllowedAce failed")
        error = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,  # SE_FILE_OBJECT
            0x00000004 | 0x80000000,  # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            None,
            None,
            ctypes.addressof(acl),
            None,
        )
        if error != 0:
            raise OSError(error, f"SetNamedSecurityInfoW failed ({error})")
        # security: elevated tokens create files owned by Administrators, so
        # claim ownership after the DACL grants the current user full control.
        error = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,
            0x00000001,
            ctypes.c_void_p(current_sid),
            None,
            None,
            None,
        )
        if error != 0:
            raise OSError(error, f"SetNamedSecurityInfoW owner failed ({error})")
    finally:
        del sid_buffer


_POSIX_BACKEND = PosixPlatform()
_WINDOWS_BACKEND = WindowsPlatform()


def current() -> PosixPlatform | WindowsPlatform:
    """The host backend; tests inject a fake by patching ``current``."""
    return _WINDOWS_BACKEND if os.name == "nt" else _POSIX_BACKEND


def attestation_label() -> str:
    return current().attestation_label


def resolve_shell(env: Mapping[str, str] | None = None) -> str:
    return current().resolve_shell(env)


def lock_exclusive(fd: int, *, timeout: float | None, path: Path, what: str) -> None:
    current().lock_exclusive(fd, timeout=timeout, path=path, what=what)


def unlock(fd: int) -> None:
    current().unlock(fd)


def write_lock_owner(fd: int, text: str) -> None:
    current().write_lock_owner(fd, text)


def process_alive(pid: int) -> bool:
    return current().process_alive(pid)


def key_permissions_ok(path: Path) -> bool:
    return current().key_permissions_ok(path)


def key_permission_detail() -> str:
    return getattr(current(), "key_permission_detail", "key must be private to the current user")


def restrict_key(path: Path) -> None:
    current().restrict_key(path)


def apply_staged_mode(fd: int, path: Path, mode: int) -> None:
    current().apply_staged_mode(fd, path, mode)


def open_attestation_tty() -> Any:
    return current().open_attestation_tty()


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
