"""Cross-platform helpers: locking, atomic JSON, detached spawns, pid probing.

Everything here is standard library only and must work on Windows and POSIX
(Python >= 3.10).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

# Paths already locked by the current thread.  The OS lock is per file handle,
# so re-entering the same lock from the same thread (reap() -> finalize())
# would deadlock against itself.  Tracking it per thread keeps the OS lock for
# cross-thread and cross-process exclusion while making nested use a no-op.
_LOCAL = threading.local()

DETACHED_PROCESS = 0x00000008  # NOT used for spawns: see CREATE_NO_WINDOW
# Hide the console window for detached spawns.  DETACHED_PROCESS alone is wrong
# here: the uv python.exe trampoline is console-less, so the real interpreter it
# launches allocates a new *visible* console.  A hidden console created at spawn
# time is inherited all the way down.
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
STILL_ACTIVE = 259


def iso(ts: float | None = None) -> str:
    """Local ISO-8601 timestamp with second precision."""
    ts = time.time() if ts is None else ts
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def write_json(path: Path, obj: Any) -> None:
    """Write JSON atomically (temp file + os.replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    # On Windows os.replace fails with WinError 5 while another process has
    # the destination open (plain readers do not share delete), so retry
    # briefly instead of losing the write.
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


class FileLock:
    """Exclusive advisory lock on a side-car file (msvcrt on Windows, fcntl elsewhere)."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path = Path(path)
        self._key = self.path.resolve()
        self.timeout = timeout
        self._fh = None
        self._nested = False

    @staticmethod
    def _held() -> set[Path]:
        held = getattr(_LOCAL, "paths", None)
        if held is None:
            held = set()
            _LOCAL.paths = held
        return held

    def __enter__(self) -> "FileLock":
        held = self._held()
        if self._key in held:
            # Same thread already owns this lock (reap() -> finalize()).
            self._nested = True
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+b")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if IS_WINDOWS:
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.add(self._key)
                return self
            except OSError:
                if time.monotonic() > deadline:
                    self._fh.close()
                    self._fh = None
                    raise TimeoutError(f"could not lock {self.path}")
                time.sleep(0.02)

    def __exit__(self, *exc: object) -> None:
        if self._nested:
            self._nested = False
            return
        if self._fh is not None:
            try:
                if IS_WINDOWS:
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None
        self._held().discard(self._key)


def spawn_detached(argv: list[str], cwd: str | None = None, env: dict | None = None,
                   out_path: Path | None = None) -> int:
    """Start a detached process and return its pid.

    On Windows the process gets a hidden console (``CREATE_NO_WINDOW``) so no
    black window flashes for supervisors, workers or the commands they spawn.
    It does **not** survive the Host quitting: the app cleans up every process
    spawned from its shell tool (measured 2026-12-09: python, a renamed python
    copy and a cmd loop all died on tray-Quit). That is why the supervisor
    heartbeats and the reaper publishes a ``lost`` wake after the app restarts.
    """
    kwargs: dict[str, Any] = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, close_fds=True)
    out = None
    try:
        if out_path is not None:
            out_path = Path(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out = open(out_path, "ab")
            kwargs["stdout"] = out
            kwargs["stderr"] = out
        else:
            kwargs["stdout"] = subprocess.DEVNULL
            kwargs["stderr"] = subprocess.DEVNULL
        if not IS_WINDOWS:
            kwargs["start_new_session"] = True
            return subprocess.Popen(argv, **kwargs).pid
        flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen(argv, creationflags=flags, **kwargs).pid
    finally:
        if out is not None:
            out.close()


def pid_state(pid: int) -> tuple[bool, int | None]:
    """Return (alive, exit_code). exit_code is None while alive or unknown."""
    if pid <= 0:
        return False, None
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False, None
        try:
            code = wintypes.DWORD(0)
            k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False, None
            if code.value == STILL_ACTIVE:
                return True, None
            return False, int(code.value)
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, None
    try:  # a zombie has a pid entry but can never make progress again
        tail = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        if tail.rsplit(")", 1)[1].split()[0] == "Z":
            return False, None
    except (OSError, IndexError):
        pass
    return True, None


def proc_start(pid: int) -> int | None:
    """Kernel start time (jiffies) of a pid on Linux, None elsewhere/unknown.

    Stored next to a pid at spawn so the reaper can tell the job's process from
    a recycled pid that merely reused the number.
    """
    if IS_WINDOWS or pid <= 0:
        return None
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        fields = stat.rsplit(")", 1)[1].split()
        return int(fields[19])  # field 22 of /proc/pid/stat, after state/ppid/...
    except (OSError, IndexError, ValueError):
        return None


def pid_alive(pid: int | None, start: int | None = None) -> bool:
    """Alive now, and (when recorded) the same process that was spawned."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not pid_state(pid)[0]:
        return False
    if start is not None:
        actual = proc_start(pid)
        return actual is None or actual == int(start)
    return True


def pid_exit_code(pid: int) -> int | None:
    alive, code = pid_state(pid)
    return None if alive else code


def terminate_pid(pid: int, grace: float = 5.0) -> None:
    """Ask a process to stop, then force it (Windows: TerminateProcess)."""
    if pid <= 0:
        return
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        handle = k32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
                                 False, int(pid))
        if handle:
            try:
                k32.TerminateProcess(handle, 1)
            finally:
                k32.CloseHandle(handle)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not pid_state(pid)[0]:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def kill_proc(proc: subprocess.Popen, grace: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def tail_lines(path: Path, n: int = 20, chunk: int = 65536) -> list[str]:
    """Last n lines of a (possibly large) file, read from the end."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            data = b""
            while pos > 0 and data.count(b"\n") <= n:
                step = min(chunk, pos)
                pos -= step
                fh.seek(pos)
                data = fh.read(step) + data
                if pos == 0:
                    break
        text = data.decode("utf-8", "replace")
        lines = [ln.rstrip("\r") for ln in text.splitlines()]
        return lines[-n:] if n > 0 else lines
    except OSError:
        return []


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
