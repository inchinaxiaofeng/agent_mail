"""Windows internal outgoing auto-sync daemon and per-user login shortcut."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import outgoing
from .live_platform import ensure_private_file, private_directory
from .store import ValidationError, resolve_home
from .sync import _file_lock
from .team_runtime import _lock as _try_lock

_NAME = "Agent Mail Outgoing Sync"
_DEFAULT_INTERVAL = 2.0
_DEFAULT_DEBOUNCE = 1.5
_ERROR_BACKOFF = 5.0


def _state_dir(home: Path) -> Path:
    return resolve_home(home) / "tmp"


def _workdir(home: Path) -> Path:
    return _state_dir(home) / "outgoing-background"


def _log(home: Path) -> Path:
    return _state_dir(home) / "outgoing-sync.log"


def _lock_path(home: Path) -> Path:
    return _state_dir(home) / "outgoing-sync.lock"


def _stop_path(home: Path) -> Path:
    return _state_dir(home) / "outgoing-sync.stop"


def _owner_path(home: Path) -> Path:
    return _state_dir(home) / "outgoing-sync.json"


def _args(home: Path, expected_origin: str) -> list[str]:
    return [
        "-E",
        "-B",
        "-X",
        "utf8",
        "-m",
        "agent_mail",
        "outgoing",
        "daemon",
        "--home",
        str(resolve_home(home)),
        "--expected-origin",
        expected_origin,
    ]


def background_log(home: Path) -> None:
    """pythonw has no console streams when launched at sign-in."""
    private_directory(_state_dir(home))
    ensure_private_file(_log(home))
    sys.stdout = sys.stderr = _log(home).open("a", encoding="utf-8", buffering=1)


def _snapshot(messages_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Lightweight directory snapshot of outbound-eligible message files."""
    if not messages_dir.is_dir():
        return ()
    entries = []
    try:
        with os.scandir(messages_dir) as it:
            for entry in it:
                if not entry.name.endswith(".md") or not outgoing.NAME.fullmatch(entry.name):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append((entry.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return ()
    entries.sort()
    return tuple(entries)


def _unlock(stream) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_UN)
    except OSError:
        pass


def running(home: Path | None = None) -> bool:
    """Return True if an outgoing daemon currently holds the runtime lock."""
    path = _lock_path(home)
    if not path.exists():
        return False
    try:
        handle = path.open("a+b")
    except OSError:
        return False
    try:
        if _try_lock(handle):
            _unlock(handle)
            return False
        return True
    finally:
        handle.close()


def owner(home: Path | None = None) -> dict | None:
    if not running(home):
        return None
    path = _owner_path(home)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def stop(home: Path | None = None) -> None:
    """Signal the running outgoing daemon to exit cleanly."""
    private_directory(_state_dir(home))
    _stop_path(home).write_text("stop\n", encoding="utf-8")


def watch_loop(
    home: Path,
    expected_origin: str,
    *,
    interval: float = _DEFAULT_INTERVAL,
    debounce: float = _DEFAULT_DEBOUNCE,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
    run_fn=None,
) -> int:
    """Watch ~/.agent_mail/messages and run outgoing.run() with debounce and error isolation."""
    home = resolve_home(home)
    outgoing.verify_target(home, expected_origin)
    private_directory(_state_dir(home))
    run_sync = run_fn or outgoing.run

    lock_file = _lock_path(home)
    ensure_private_file(lock_file)
    handle = lock_file.open("a+b")
    if not _try_lock(handle):
        handle.close()
        return 0

    stop_file = _stop_path(home)
    owner_file = _owner_path(home)
    try:
        try:
            stop_file.unlink()
        except FileNotFoundError:
            pass
        ensure_private_file(owner_file)
        owner_file.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "instance": uuid.uuid4().hex,
                    "home": str(home),
                }
            ),
            encoding="utf-8",
        )

        messages_dir = home / "messages"
        last_snap = _snapshot(messages_dir)
        pending_since: float | None = None
        backoff_until = 0.0

        def _invoke() -> None:
            nonlocal backoff_until
            try:
                rc = run_sync(home, expected_origin)
                if rc != 0:
                    backoff_until = clock_fn() + _ERROR_BACKOFF
                else:
                    backoff_until = 0.0
            except Exception as exc:
                print(
                    time.strftime("%F %T"),
                    "outgoing daemon cycle deferred:",
                    type(exc).__name__,
                    file=sys.stderr,
                    flush=True,
                )
                backoff_until = clock_fn() + _ERROR_BACKOFF

        # Run once on startup (mirrors launchd RunAtLoad).
        _invoke()

        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            if stop_event is not None and stop_event.is_set():
                break
            if stop_file.exists():
                break
            cycles += 1
            now = clock_fn()
            snap = _snapshot(messages_dir)
            if snap != last_snap:
                last_snap = snap
                pending_since = now
            elif pending_since is not None and (now - pending_since) >= debounce:
                if now >= backoff_until:
                    pending_since = None
                    _invoke()
            sleep_fn(interval)
        return 0
    finally:
        try:
            stop_file.unlink()
        except OSError:
            pass
        try:
            owner_file.unlink()
        except OSError:
            pass
        _unlock(handle)
        handle.close()


def _shortcut() -> Path:
    if os.name != "nt" or sys.platform != "win32":
        raise ValidationError("The Windows startup installer requires native Windows")
    from win32com.shell import shell, shellcon

    folder = shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP | 0x4000, None, 0)
    return Path(folder) / (_NAME + ".lnk")


def _link(path: Path, executable: Path | None = None, *, args: list[str] | None = None, workdir: Path | None = None):
    """Use native Unicode Shell links. Never launch or resolve a pre-existing link."""
    import pythoncom
    from win32com.shell import shell

    pythoncom.CoInitialize()
    try:
        link = pythoncom.CoCreateInstance(
            shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
        )
        file = link.QueryInterface(pythoncom.IID_IPersistFile)
        if executable is not None:
            link.SetPath(str(executable))
            link.SetWorkingDirectory(str(workdir))
            link.SetArguments(subprocess.list2cmdline(args or []))
            link.SetDescription(_NAME)
            file.Save(str(path), True)
            return None
        file.Load(str(path))
        target = Path(link.GetPath(0)[0])
        if link.GetDescription() != _NAME or target.name.lower() != "pythonw.exe":
            raise ValidationError("Unrecognized Agent Mail outgoing startup shortcut")
        return target, Path(link.GetWorkingDirectory()), link.GetArguments()
    except pythoncom.com_error as exc:
        raise ValidationError("Cannot access the Agent Mail outgoing startup shortcut") from exc
    finally:
        pythoncom.CoUninitialize()


def _existing(path: Path, home: Path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValidationError("Invalid Agent Mail outgoing startup shortcut")
    if path.exists():
        target, cwd, cmdline = _link(path)
        if cwd != _workdir(home):
            raise ValidationError("Startup shortcut belongs to another profile")
        return target, cwd, cmdline
    return None


def status(home: Path | None = None) -> dict:
    home = resolve_home(home)
    shortcut = _shortcut()
    return dict(
        installed=bool(_existing(shortcut, home)),
        running=running(home),
        log=str(_log(home)),
        startup=str(shortcut),
    )


def _start(executable: Path, home: Path, expected_origin: str) -> None:
    if running(home):
        return
    args = _args(home, expected_origin)
    with _log(home).open("ab") as out:
        proc = subprocess.Popen(
            [str(executable), *args],
            cwd=_workdir(home),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    deadline = time.monotonic() + 12
    while not running(home):
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise ValidationError(f"Background outgoing sync did not start. Check {_log(home)}")
        time.sleep(0.1)
    threading.Thread(target=proc.wait, daemon=True).start()


def install(home: Path | None, expected_origin: str) -> dict:
    home = resolve_home(home)
    outgoing.verify_target(home, expected_origin)
    shortcut = _shortcut()
    executable = Path(sys.executable).with_name("pythonw.exe")
    if not executable.is_absolute() or not executable.is_file():
        raise ValidationError("Install Python with pythonw.exe to enable background outgoing sync")
    workdir = _workdir(home)
    args = _args(home, expected_origin)
    expected_cmdline = subprocess.list2cmdline(args)
    private_directory(_state_dir(home))
    private_directory(workdir)
    ensure_private_file(_log(home))
    with _file_lock(workdir / "install.lock"):
        old = _existing(shortcut, home)
        if old != (executable, workdir, expected_cmdline):
            if running(home):
                raise ValidationError(
                    "Service active. Uninstall when idle before switching Python environments or origin."
                )
            shortcut.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=shortcut.parent) as tmp:
                staged = Path(tmp) / shortcut.name
                _link(staged, executable, args=args, workdir=workdir)
                if _existing(staged, home) != (executable, workdir, expected_cmdline):
                    raise ValidationError("Windows changed the Agent Mail outgoing startup shortcut")
                _start(executable, home, expected_origin)
                os.replace(staged, shortcut)
        else:
            _start(executable, home, expected_origin)
        return status(home)


def uninstall(home: Path | None = None) -> dict:
    home = resolve_home(home)
    shortcut = _shortcut()
    workdir = _workdir(home)
    private_directory(_state_dir(home))
    private_directory(workdir)
    with _file_lock(workdir / "install.lock"):
        if _existing(shortcut, home):
            shortcut.unlink()
        if running(home):
            stop(home)
            deadline = time.monotonic() + 12
            while running(home) and time.monotonic() < deadline:
                time.sleep(0.1)
        return status(home)


def cli(sub, common) -> None:
    p = sub.add_parser("outgoing", parents=[common], help="Internal outgoing auto-sync daemon and Windows startup")
    op = p.add_subparsers(dest="outgoing_command", required=True)

    p_run = op.add_parser("run", help="Run a single outgoing sync pass")
    p_run.add_argument("--expected-origin", required=True, help="Pinned mail remote URL without credentials")

    p_daemon = op.add_parser("daemon", help="Watch messages directory and auto-sync outgoing mail")
    p_daemon.add_argument("--expected-origin", required=True, help="Pinned mail remote URL without credentials")
    p_daemon.add_argument("--interval", type=float, default=_DEFAULT_INTERVAL, help="Poll interval in seconds")
    p_daemon.add_argument("--debounce", type=float, default=_DEFAULT_DEBOUNCE, help="Debounce window in seconds")

    p_install = op.add_parser("install", help="Install per-user Windows Startup shortcut for outgoing sync")
    p_install.add_argument("--expected-origin", required=True, help="Pinned mail remote URL without credentials")

    op.add_parser("uninstall", help="Remove Windows Startup shortcut and stop outgoing sync daemon")
    op.add_parser("status", help="Show Windows outgoing sync daemon and shortcut status")


def dispatch(args) -> int:
    home = resolve_home(getattr(args, "home", None))
    action = args.outgoing_command
    if action == "run":
        return outgoing.run(home, args.expected_origin)
    if action == "daemon":
        if sys.stdout is None or sys.stderr is None:
            background_log(home)
        return watch_loop(
            home,
            args.expected_origin,
            interval=args.interval,
            debounce=args.debounce,
        )
    if action == "install":
        print(json.dumps(install(home, args.expected_origin), ensure_ascii=False))
        return 0
    if action == "uninstall":
        print(json.dumps(uninstall(home), ensure_ascii=False))
        return 0
    if action == "status":
        print(json.dumps(status(home), ensure_ascii=False))
        return 0
    raise ValidationError(f"Unknown outgoing action: {action}")
