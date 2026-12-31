"""Lightweight cross-platform compatibility helpers for macOS, Linux, and Windows."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import uuid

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


def atomic_write_text(
    target: Path | str,
    content: str | bytes,
    *,
    mode: Optional[int] = None,
    tmp_dir: Optional[Path | str] = None,
    newline: Optional[str] = None,
) -> None:
    """Atomically write text or bytes via a unique temp file + fsync + os.replace."""
    dest = Path(target)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tmp_dir) if tmp_dir is not None else dest.parent
    stage_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = stage_dir / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    is_bytes = isinstance(content, (bytes, bytearray))
    open_mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    create_mode = 0o600 if mode is None else mode
    try:
        fd = os.open(tmp_path, open_mode, create_mode)
        if is_bytes:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def quarantine_corrupt_file(path: Path | str, *, logger: Optional[logging.Logger] = None) -> Optional[Path]:
    """Move a corrupt JSON state file aside as ``<name>.corrupt-<ts>`` for forensics."""
    src = Path(path)
    if not src.exists() or src.is_symlink():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = src.with_name(f"{src.name}.corrupt-{stamp}-{uuid.uuid4().hex[:6]}")
    try:
        os.replace(src, dest)
        if logger is not None:
            logger.warning("Quarantined corrupt state file %s -> %s", src, dest)
        return dest
    except OSError:
        return None


def read_json_safe(
    path: Path | str,
    *,
    default: Any = None,
    expected_type: Optional[type] = dict,
    quarantine: bool = False,
    logger: Optional[logging.Logger] = None,
) -> Any:
    """Read a recoverable JSON cache/hint file; never crash on missing or corrupt data."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return default
    except (OSError, ValueError, TypeError) as exc:
        if quarantine:
            quarantine_corrupt_file(target, logger=logger)
        if logger is not None:
            logger.warning("Ignoring unreadable JSON file %s: %s", target, exc)
        return default
    if expected_type is not None and not isinstance(data, expected_type):
        if quarantine:
            quarantine_corrupt_file(target, logger=logger)
        if logger is not None:
            logger.warning(
                "Ignoring unexpected JSON root type in %s (expected %s)",
                target,
                expected_type.__name__,
            )
        return default
    return data


def read_json_strict(
    path: Path | str,
    *,
    error_cls: type[Exception] = ValueError,
    label: str = "",
    expected_type: Optional[type] = dict,
) -> Any:
    """Read an authoritative JSON file (anchor/queue/metadata); fail closed on corruption."""
    target = Path(path)
    name = label or target.name
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError) as exc:
        raise error_cls(f"Corrupted or unreadable {name} ({target}): {exc}") from exc
    if expected_type is not None and not isinstance(data, expected_type):
        raise error_cls(
            f"Invalid {name} ({target}): expected {expected_type.__name__}"
        )
    return data


def _is_sqlite_lock_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def connect_sqlite(
    target: Path | str,
    *,
    timeout: float = 10.0,
    busy_timeout_ms: Optional[int] = None,
    readonly: bool = False,
    retries: int = 3,
    retry_base_delay: float = 0.05,
    **kwargs: Any,
) -> sqlite3.Connection:
    """Open SQLite with consistent timeout, PRAGMA busy_timeout, and lock-contention retry."""
    use_uri = bool(kwargs.pop("uri", False))
    if isinstance(target, str) and target.startswith("file:"):
        dsn: str | Path = target
        use_uri = True
    elif readonly:
        dsn = Path(target).absolute().as_uri() + "?mode=ro"
        use_uri = True
    else:
        dsn = str(target)
    wait_ms = max(1, int(timeout * 1000)) if busy_timeout_ms is None else max(0, int(busy_timeout_ms))
    attempts = max(1, int(retries) + 1)
    last_exc: Optional[sqlite3.OperationalError] = None
    for attempt in range(attempts):
        conn: Optional[sqlite3.Connection] = None
        try:
            connect_kwargs = dict(kwargs)
            if use_uri:
                connect_kwargs["uri"] = True
            conn = sqlite3.connect(dsn, timeout=timeout, **connect_kwargs)
            conn.execute(f"PRAGMA busy_timeout = {wait_ms}")
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if not _is_sqlite_lock_error(exc) or attempt + 1 >= attempts:
                raise
            last_exc = exc
            time.sleep(retry_base_delay * (2 ** attempt))
    assert last_exc is not None  # pragma: no cover
    raise last_exc
