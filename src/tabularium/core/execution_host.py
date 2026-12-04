"""Cross-platform subprocess execution host, process-tree containment, and worker write sandboxing.

Separates three concerns that were previously tangled inside `tool_execute_command`:
1. Completion by process exit rather than grandchild pipe EOF: daemon-spawning CLIs (`agent-browser`,
   local servers, detached `wait_for_pids` runners) return as soon as the foreground shell exits
   instead of hanging `communicate()` for 60 seconds and getting killed on timeout.
2. OS process primitives in one module (`WindowsHost` Job Objects vs POSIX process groups `setsid`/`killpg`),
   allowing Tabularium to run natively on Windows, Linux, and macOS.
3. Optional kernel-enforced filesystem write sandboxing on background workers (`bwrap` on Linux,
   `sandbox-exec` on macOS) driven by the same write-root calculation as `core/boundary.py`.
"""
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading

_REAL_POPEN = subprocess.Popen


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            state = proc_stat.read_text(encoding="utf-8", errors="ignore").rsplit(")", 1)[-1].split()[0]
            if state == "Z":
                return False
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def process_created(pid):
    """Creation timestamp for a live PID, `0` when no such live process exists, or `None` when unobservable."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return 0
    if pid <= 0:
        return 0
    if sys.platform == "win32":
        try:
            import pywintypes
            import win32api
            import win32process
            handle = None
            try:
                handle = win32api.OpenProcess(0x1000, False, pid)
                if win32process.GetExitCodeProcess(handle) != 259:
                    return 0
                return win32process.GetProcessTimes(handle)["CreationTime"].timestamp()
            except pywintypes.error as exc:
                return 0 if exc.winerror == 87 else None
            finally:
                if handle is not None:
                    handle.Close()
        except ImportError:
            return 1.0 if pid_alive(pid) else 0
    if not pid_alive(pid):
        return 0
    proc_dir = Path(f"/proc/{pid}")
    if proc_dir.exists():
        try:
            return proc_dir.stat().st_mtime
        except OSError:
            pass
    return 1.0


def kill_tree(pid: int) -> None:
    """Terminate `pid` and all of its descendant processes across Windows and POSIX."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _attach_windows_job(proc, *, sandboxed: bool = False):
    """Attach a Windows Job Object without KILL_ON_JOB_CLOSE so normal shell exit spares intentionally
    launched daemons, while `TerminateJobObject` on timeout kills every descendant atomically.
    When `sandboxed=True` (background workers), kernel UI restrictions block clipboard read/write,
    display/system tampering and ExitWindows, and cap active child processes at 64.
    """
    if sys.platform != "win32":
        return None
    pid = getattr(proc, "pid", None)
    if type(pid) is not int or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        if sandboxed:
            class _UI_RESTRICTIONS(ctypes.Structure):
                _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class _BASIC_LIMITS(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _EXTENDED_LIMITS(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMITS),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            ui = _UI_RESTRICTIONS(0x02 | 0x04 | 0x08 | 0x10 | 0x20 | 0x80)
            k32.SetInformationJobObject(job, 4, ctypes.byref(ui), ctypes.sizeof(ui))
            ext = _EXTENDED_LIMITS()
            ext.BasicLimitInformation.LimitFlags = 0x0400 | 0x0008
            ext.BasicLimitInformation.ActiveProcessLimit = 64
            k32.SetInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext))
        ph = k32.OpenProcess(0x0101, False, pid)
        if not ph:
            k32.CloseHandle(job)
            return None
        try:
            if not k32.AssignProcessToJobObject(job, ph):
                k32.CloseHandle(job)
                return None
        finally:
            k32.CloseHandle(ph)
        return int(job)
    except Exception:
        return None


def _close_windows_job(job_handle, *, terminate: bool = False) -> None:
    if not job_handle or sys.platform != "win32":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = ctypes.c_void_p(int(job_handle))
        if terminate:
            k32.TerminateJobObject(handle, 1)
        k32.CloseHandle(handle)
    except Exception:
        pass


def _cancel_windows_thread_io(thread_ident: int | None) -> None:
    """Abort a blocking Win32 `ReadFile` on an anonymous pipe after the foreground process exits."""
    if not thread_ident or sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.OpenThread.restype = wintypes.HANDLE
        th = k32.OpenThread(0x0001, False, int(thread_ident))  # THREAD_TERMINATE required by CancelSynchronousIo
        if not th:
            return
        try:
            k32.CancelSynchronousIo(th)
        finally:
            k32.CloseHandle(th)
    except Exception:
        pass


_BWRAP_USABLE: bool | None = None


def _bwrap_usable() -> bool:
    """True when `bwrap` can create an unprivileged mount/user namespace on this Linux host
    (Ubuntu 24.04 AppArmor `apparmor_restrict_unprivileged_userns=1` and unprivileged containers block it).
    """
    global _BWRAP_USABLE
    if _BWRAP_USABLE is not None:
        return _BWRAP_USABLE
    bwrap = shutil.which("bwrap")
    if not sys.platform.startswith("linux") or not bwrap:
        _BWRAP_USABLE = False
        return False
    true_bin = shutil.which("true") or "/bin/true"
    try:
        probe = _REAL_POPEN(
            [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--", true_bin],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _BWRAP_USABLE = (probe.wait(timeout=5) == 0)
    except Exception:
        _BWRAP_USABLE = False
    return _BWRAP_USABLE


def shell_argv(command: str, *, sandbox_roots: list[Path] | None = None) -> list[str]:
    """Platform shell argv; applies kernel write sandboxing on Linux (`bwrap`) and macOS (`sandbox-exec`) when `sandbox_roots` is given."""
    if sys.platform == "win32":
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    sh = shutil.which("bash") or "/bin/sh"
    if sandbox_roots:
        roots = [str(Path(r).resolve()) for r in sandbox_roots if Path(r).exists()]
        if sys.platform.startswith("linux") and shutil.which("bwrap") and roots:
            argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
            for r in roots:
                argv.extend(["--bind", r, r])
            argv.extend(["--die-with-parent", "--", sh, "-c", command])
            return argv
        if sys.platform == "darwin" and shutil.which("sandbox-exec") and roots:
            subpaths = " ".join(f'(subpath "{r.replace(chr(34), "")}")' for r in ["/tmp", "/private/tmp", "/dev", *roots])
            profile = f"(version 1)(allow default)(deny file-write*)(allow file-write* {subpaths})"
            return ["sandbox-exec", "-p", profile, sh, "-c", command]
    return [sh, "-c", command]


def spawn_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


def try_lock_fd(fd: int) -> bool:
    """Acquire an OS-level non-blocking exclusive byte/file lock on `fd` (`msvcrt` on Windows, `fcntl` on POSIX)."""
    if sys.platform == "win32":
        import errno
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK, 36):
                return False
            raise
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError:
        return False


def unlock_fd(fd: int) -> None:
    """Release an OS-level exclusive lock previously acquired via `try_lock_fd`."""
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def run_shell(
    command: str,
    *,
    cwd=None,
    env=None,
    timeout: float = 60,
    popen_fn=None,
    sandbox_roots: list[Path] | None = None,
) -> tuple[bytes, bytes, int | None, bool]:
    """Execute `command` bounded by foreground shell exit rather than grandchild pipe EOF.
    Returns `(stdout_bytes, stderr_bytes, returncode, timed_out)`.
    """
    launcher = popen_fn or subprocess.Popen
    argv = shell_argv(command, sandbox_roots=sandbox_roots)
    if argv and argv[0] == "bwrap" and popen_fn is None and not _bwrap_usable():
        argv = shell_argv(command, sandbox_roots=None)
    proc = launcher(
        argv,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        **spawn_kwargs(),
    )
    # Unit-test mocks (`MagicMock` or minimal `Proc` stubs) lack real OS pipe descriptors / `wait`.
    if (
        type(getattr(proc, "pid", None)) is not int
        or not callable(getattr(proc, "wait", None))
        or not isinstance(getattr(proc, "stdout", None), io.IOBase)
    ):
        try:
            out, err = proc.communicate(timeout=timeout)
            return out or b"", err or b"", getattr(proc, "returncode", 0), False
        except subprocess.TimeoutExpired:
            kill_tree(getattr(proc, "pid", 0))
            try:
                out, err = proc.communicate(timeout=2)
            except Exception:
                out, err = b"", b""
            return out or b"", err or b"", getattr(proc, "returncode", None), True

    job_handle = _attach_windows_job(proc, sandboxed=bool(sandbox_roots))
    out_buf = bytearray()
    err_buf = bytearray()
    stop_drain = threading.Event()

    def _drain(stream, sink: bytearray):
        try:
            if not hasattr(stream, "fileno"):
                while True:
                    chunk = stream.read(16384)
                    if not chunk:
                        break
                    sink.extend(chunk)
                return
            fd = stream.fileno()
            if sys.platform != "win32":
                import select
                os.set_blocking(fd, False)
                while True:
                    ready, _, _ = select.select([fd], [], [], 0.05)
                    if ready:
                        try:
                            chunk = os.read(fd, 16384)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            break
                        sink.extend(chunk)
                    elif stop_drain.is_set():
                        break
            else:
                while True:
                    chunk = os.read(fd, 16384)
                    if not chunk:
                        break
                    sink.extend(chunk)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True, name="exec-stdout")
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True, name="exec-stderr")
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout)
        stop_drain.set()
        # Foreground shell exited: give pipes 150ms to flush buffered bytes, then return immediately even if
        # an intentionally spawned background daemon inherited a pipe handle.
        t_out.join(timeout=0.15)
        t_err.join(timeout=0.15)
    except subprocess.TimeoutExpired:
        timed_out = True
        stop_drain.set()
        _close_windows_job(job_handle, terminate=True)
        job_handle = None
        kill_tree(proc.pid)
        try:
            proc.wait(timeout=3)
        except Exception:
            pass
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)
    finally:
        stop_drain.set()
        _close_windows_job(job_handle, terminate=False)
        for t, s in ((t_out, proc.stdout), (t_err, proc.stderr)):
            if t.is_alive():
                _cancel_windows_thread_io(t.ident)
                t.join(timeout=0.2)
            if s is not None and not t.is_alive():
                try:
                    s.close()
                except Exception:
                    pass
    return bytes(out_buf), bytes(err_buf), proc.returncode, timed_out
