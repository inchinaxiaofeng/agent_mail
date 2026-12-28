"""Lightweight cross-platform compatibility helpers for macOS, Linux, and Windows."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

LOGGER = logging.getLogger("agent_mail.platform_compat")

APPLESCRIPT_NOTIFY = (
    "on run argv\n"
    "  display notification (item 3 of argv) "
    "with title (item 1 of argv) subtitle (item 2 of argv)\n"
    "end run"
)

APPLESCRIPT_NOTIFY_SOUND = (
    "on run argv\n"
    "  display notification (item 3 of argv) "
    "with title (item 1 of argv) subtitle (item 2 of argv) sound name (item 4 of argv)\n"
    "end run"
)


def _sanitize_single_line(text: str, max_len: int = 200) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def try_lock_file(fp: Any, *, blocking: bool = False) -> bool:
    """Acquire an exclusive lock on open file ``fp``. Returns False on contention or error."""
    try:
        fd = fp.fileno() if hasattr(fp, "fileno") else int(fp)
    except (OSError, TypeError, ValueError):
        return False

    if os.name == "nt":
        if msvcrt is None:
            return False
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            if hasattr(fp, "seek"):
                fp.seek(0)
            msvcrt.locking(fd, mode, 1)
            return True
        except OSError:
            return False

    if fcntl is None:
        return False
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(fd, flags)
        return True
    except OSError:
        return False


def unlock_file(fp: Any) -> None:
    """Release an exclusive lock on open file ``fp`` without raising."""
    try:
        fd = fp.fileno() if hasattr(fp, "fileno") else int(fp)
    except (OSError, TypeError, ValueError):
        return

    if os.name == "nt":
        if msvcrt is None:
            return
        try:
            if hasattr(fp, "seek"):
                fp.seek(0)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return

    if fcntl is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def notify_desktop(
    title: str,
    message: str,
    sound: str = "Glass",
    *,
    subtitle: str = "",
) -> bool:
    """Send a desktop notification on macOS; safe no-op returning False elsewhere."""
    if os.name == "nt" or sys.platform != "darwin":
        return False
    osascript = "/usr/bin/osascript"
    if not os.path.exists(osascript):
        return False

    clean_sound = _sanitize_single_line(sound, max_len=64) if sound else ""
    if clean_sound:
        script = APPLESCRIPT_NOTIFY_SOUND
        argv = [
            _sanitize_single_line(title, max_len=120),
            _sanitize_single_line(subtitle, max_len=120),
            _sanitize_single_line(message, max_len=200),
            clean_sound,
        ]
    else:
        script = APPLESCRIPT_NOTIFY
        argv = [
            _sanitize_single_line(title, max_len=120),
            _sanitize_single_line(subtitle, max_len=120),
            _sanitize_single_line(message, max_len=200),
        ]

    cmd = [osascript, "-e", script, "--", *argv]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        LOGGER.exception("Failed to send desktop notification")
        return False


def _as_path(value: Path | str) -> Path:
    return value if isinstance(value, Path) else Path(value)


def default_agentapi_path(home: Optional[Path | str] = None) -> Path:
    """Return the platform-appropriate Antigravity Desktop ``agentapi`` binary path."""
    base = _as_path(home).expanduser() if home is not None else Path.home()
    bin_dir = base / ".gemini" / "antigravity" / "bin"
    if os.name == "nt":
        exe = bin_dir / "agentapi.exe"
        if exe.exists():
            return exe
        plain = bin_dir / "agentapi"
        if plain.exists():
            return plain
        return exe
    return bin_dir / "agentapi"


def pid_alive(pid: int) -> bool:
    """Safely check whether process ``pid`` is alive on POSIX or Windows."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        if pid == os.getpid():
            return True
        try:
            import ctypes

            kernel32 = getattr(ctypes, "windll", None)
            if kernel32 is None:
                return False
            k32 = kernel32.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return k32.GetLastError() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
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


def _snapshot_path(path: Path) -> Tuple[Any, ...]:
    try:
        st = path.stat()
    except OSError:
        return (False,)
    if path.is_dir():
        entries: List[Tuple[str, int, int]] = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                        entries.append((entry.name, est.st_mtime_ns, est.st_size))
                    except OSError:
                        entries.append((entry.name, 0, 0))
        except OSError:
            pass
        entries.sort()
        return (True, "dir", st.st_mtime_ns, len(entries), tuple(entries))
    return (True, "file", st.st_mtime_ns, st.st_size)


def _snapshot_paths(paths: Sequence[Path]) -> Dict[str, Tuple[Any, ...]]:
    return {str(p): _snapshot_path(p) for p in paths}


class DirectoryWatcher:
    """Watch files/directories via kqueue on macOS/BSD, falling back to mtime polling."""

    def __init__(self, paths: Iterable[Path | str], *, poll_interval: float = 0.25) -> None:
        self.paths: List[Path] = [_as_path(p) for p in paths]
        self.poll_interval: float = max(0.02, float(poll_interval))
        self._kq: Any = None
        self._fds: List[int] = []
        self._reopen_mask: int = 0
        self._snapshot: Dict[str, Tuple[Any, ...]] = {}
        self._backend: str = "poll"
        self._setup()

    @property
    def backend(self) -> str:
        return self._backend

    def _close_kqueue(self) -> None:
        if self._kq is not None:
            try:
                self._kq.close()
            except OSError:
                pass
            self._kq = None
        for fd in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds = []

    def _setup(self) -> None:
        self._close_kqueue()
        self._snapshot = _snapshot_paths(self.paths)
        existing = [p for p in self.paths if p.exists()]
        if os.name == "nt" or not existing or not hasattr(select, "kqueue"):
            self._backend = "poll"
            return

        fds: List[int] = []
        try:
            for p in existing:
                fds.append(os.open(str(p), os.O_RDONLY))
            kq = select.kqueue()
            reopen_mask = (
                select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
            )
            fflags = (
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_ATTRIB
                | reopen_mask
            )
            changelist = [
                select.kevent(
                    fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=fflags,
                )
                for fd in fds
            ]
            kq.control(changelist, 0, 0)
            self._fds = fds
            self._kq = kq
            self._reopen_mask = reopen_mask
            self._backend = "kqueue"
        except OSError:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._backend = "poll"

    def wait(
        self,
        timeout: float,
        *,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Block up to ``timeout`` seconds until a change occurs. Returns True if changed."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        if self._backend == "kqueue" and self._kq is not None:
            while True:
                if stop_check is not None and stop_check():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                slice_timeout = min(0.5, remaining)
                try:
                    events = self._kq.control(None, max(1, len(self._fds)), slice_timeout)
                except InterruptedError:
                    continue
                except OSError:
                    # Fallback to polling if kqueue becomes invalid.
                    self._setup()
                    return self.wait(max(0.0, deadline - time.monotonic()), stop_check=stop_check)
                if events:
                    if any(ev.fflags & self._reopen_mask for ev in events):
                        self._setup()
                    else:
                        self._snapshot = _snapshot_paths(self.paths)
                    return True
            return False

        # Polling fallback (Windows, Linux without kqueue, or missing paths).
        while True:
            if stop_check is not None and stop_check():
                return False
            current = _snapshot_paths(self.paths)
            if current != self._snapshot:
                self._snapshot = current
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(self.poll_interval, remaining))

    def close(self) -> None:
        self._close_kqueue()

    def __enter__(self) -> "DirectoryWatcher":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()


def wait_for_changes(
    paths: Iterable[Path | str],
    timeout: float,
    *,
    poll_interval: float = 0.25,
    stop_check: Optional[Callable[[], bool]] = None,
) -> bool:
    """Convenience one-shot wrapper around :class:`DirectoryWatcher`."""
    with DirectoryWatcher(paths, poll_interval=poll_interval) as watcher:
        return watcher.wait(timeout, stop_check=stop_check)
