"""Per-user Windows login shortcut for the installed Agent Mail package."""

import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import mailboxes as mb
from .live_platform import ensure_private_file, private_directory
from .store import ValidationError
from .sync import _file_lock

_NAME = "Agent Mail Team Sync"
_ARGS = ["-E", "-B", "-X", "utf8", "-m", "agent_mail", "team", "daemon", "--auto"]


def _workdir():
    return mb.config().parent / "background"


def _log():
    return _workdir() / "team-sync.log"


def background_log():
    """pythonw has no console streams when launched at sign-in."""
    ensure_private_file(_log())
    sys.stdout = sys.stderr = _log().open("a", encoding="utf-8", buffering=1)


def _shortcut():
    if os.name != "nt" or sys.platform != "win32":
        raise ValidationError("The Windows startup installer requires native Windows")
    from win32com.shell import shell, shellcon

    # CSIDL_FLAG_DONT_VERIFY lets status work before the Startup folder exists.
    folder = shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP | 0x4000, None, 0)
    return Path(folder) / (_NAME + ".lnk")


def _link(path, executable=None):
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
            link.SetWorkingDirectory(str(_workdir()))
            link.SetArguments(subprocess.list2cmdline(_ARGS))
            link.SetDescription(_NAME)
            file.Save(str(path), True)
            return
        file.Load(str(path))
        target = Path(link.GetPath(0)[0])
        if (link.GetDescription() != _NAME or target.name.lower() != "pythonw.exe"
                or link.GetArguments() != subprocess.list2cmdline(_ARGS)):
            raise ValidationError("Unrecognized Agent Mail startup shortcut")
        return target, Path(link.GetWorkingDirectory())
    except pythoncom.com_error as exc:
        raise ValidationError("Cannot access the Agent Mail startup shortcut") from exc
    finally:
        pythoncom.CoUninitialize()


def _existing(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValidationError("Invalid Agent Mail startup shortcut")
    if path.exists():
        target, cwd = _link(path)
        if cwd != _workdir():
            raise ValidationError("Startup shortcut belongs to another profile")
        return target, cwd
    return None


def status():
    from . import team_runtime

    shortcut = _shortcut()
    return dict(installed=bool(_existing(shortcut)), running=team_runtime.running(),
                log=str(_log()), startup=str(shortcut))


def _start(executable):
    from . import team_runtime

    if team_runtime.running():
        return
    # Ignore PYTHONPATH and start in a private directory, not a checkout. Keep
    # the Python user site available for 'pip install --user' installations.
    with _log().open("ab") as out:
        proc = subprocess.Popen(
            [str(executable), *_ARGS], cwd=_workdir(), stdin=subprocess.DEVNULL,
            stdout=out, stderr=out, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    deadline = time.monotonic() + 12
    while not team_runtime.running():
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise ValidationError(f"Background sync did not start. Check {_log()}")
        time.sleep(0.1)
    # The CLI exits immediately. A long-lived embedding process should also
    # release the process handle after the independent watcher eventually exits.
    threading.Thread(target=proc.wait, daemon=True).start()


def install():
    from . import team_runtime

    shortcut = _shortcut()
    # Preserve virtual environments, even when the interpreter is a symlink.
    executable = Path(sys.executable).with_name("pythonw.exe")
    if not executable.is_absolute() or not executable.is_file():
        raise ValidationError("Install Python with pythonw.exe to enable background sync")
    private_directory(_workdir())
    ensure_private_file(_log())
    with _file_lock(_workdir() / "install.lock"):
        old = _existing(shortcut)
        if old != (executable, _workdir()):
            if team_runtime.running():
                raise ValidationError("Service active. Uninstall when idle before switching Python environments.")
            shortcut.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=shortcut.parent) as tmp:
                staged = Path(tmp) / shortcut.name
                _link(staged, executable)
                if _existing(staged) != (executable, _workdir()):
                    raise ValidationError("Windows changed the Agent Mail startup shortcut")
                _start(executable)
                os.replace(staged, shortcut)
        else:
            _start(executable)
        return status()


def uninstall():
    from . import team_runtime

    shortcut = _shortcut()
    private_directory(_workdir())
    with _file_lock(_workdir() / "install.lock"):
        if _existing(shortcut):
            shortcut.unlink()
        if team_runtime.running():
            team_runtime.stop()
            deadline = time.monotonic() + 12
            while team_runtime.running() and time.monotonic() < deadline:
                time.sleep(0.1)
        return status()
