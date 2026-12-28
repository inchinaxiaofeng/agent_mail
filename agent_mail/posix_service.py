"""User-level team watcher for macOS launchd and Linux systemd."""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import team_runtime
from .store import ValidationError

LABEL = "local.agent-mail.team-sync"
UNIT = "agent-mail-team-sync.service"
ARGS = ["-E", "-B", "-X", "utf8", "-m", "agent_mail", "team", "daemon", "--auto"]


def _path():
    if sys.platform == "darwin":
        return Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    if sys.platform.startswith("linux"):
        return Path.home() / ".config/systemd/user" / UNIT
    raise ValidationError("No login service for this platform. Run amail team daemon.")


def _exec_path():
    return os.pathsep.join(dict.fromkeys([
        str(Path(sys.executable).parent), str(Path.home() / ".local/bin"),
        *(p for p in os.get_exec_path() if p.startswith("/")),
        "/usr/local/bin", "/usr/bin", "/bin",
    ]))


def _quote(value):
    if any(c in value for c in "\n\r\0"):
        raise ValueError("Invalid login service path")
    return '"' + value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"') + '"'


def _definition():
    cmd = [sys.executable, *ARGS]
    env = {"PATH": _exec_path()}
    cli = os.environ.get("AMAIL_CODEX_BIN") or shutil.which("codex")
    if cli:
        if not Path(cli).is_absolute() or not os.access(cli, os.X_OK):
            raise ValidationError("AMAIL_CODEX_BIN must be an absolute executable path")
        env["AMAIL_CODEX_BIN"] = cli
    if sys.platform == "darwin":
        log = str(Path.home() / "Library/Logs/AgentMail/team-sync.log")
        return plistlib.dumps(dict(
            Label=LABEL, RunAtLoad=True, ThrottleInterval=30, Umask=0o077,
            KeepAlive={"SuccessfulExit": False}, ProgramArguments=cmd,
            EnvironmentVariables=env, WorkingDirectory="/",
            StandardOutPath=log, StandardErrorPath=log,
        ))
    lines = ["[Unit]", "Description=Agent Mail team sync", "[Service]", "UMask=0077",
             "WorkingDirectory=/", "Restart=on-failure", "RestartSec=30"]
    lines.extend("Environment=" + _quote(k + "=" + v) for k, v in env.items())
    lines.extend(["ExecStart=:" + " ".join(map(_quote, cmd)), "[Install]", "WantedBy=default.target"])
    return ("\n".join(lines) + "\n").encode()


def _managed(path):
    if path.is_symlink():
        return False
    if sys.platform == "darwin":
        return plistlib.loads(path.read_bytes()).get("ProgramArguments", [])[1:] == ARGS
    return 'Description=Agent Mail team sync\n' in path.read_text(encoding="utf-8") and (
        " ".join(map(_quote, ARGS)) in path.read_text(encoding="utf-8"))


def _real_home():
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _launch_job():
    job = f"gui/{os.getuid()}/{LABEL}"
    result = subprocess.run(["launchctl", "print", job], capture_output=True, text=True, timeout=6)
    if result.returncode:
        return None
    return dict(line.strip().split(" = ", 1) for line in result.stdout.splitlines()
                if line.startswith(("\tpath = ", "\tstate = ")))


def _check_account(path):
    if Path.home() != _real_home() or path.resolve() != path:
        raise ValidationError("Install only under the current desktop account")
    if sys.platform == "darwin":
        job = _launch_job()
        if job is not None and (job.get("path") != str(path) or not path.is_file() or not _managed(path)):
            raise ValidationError("Existing login service preserved. Check team service status.")
        return job


def status():
    path = _path()
    legacy = path.is_file() and not _managed(path)
    running = team_runtime.running()
    if legacy and sys.platform == "darwin":
        job = _launch_job() or {}
        running = job.get("path") == str(path) and job.get("state") == "running"
    return dict(installed=path.is_file(), startup=str(path), running=running, legacy=legacy)


def _run(*cmd):
    result = subprocess.run(cmd, capture_output=True, timeout=30)
    if result.returncode:
        raise ValidationError(f"{cmd[0]} failed: {result.stderr.decode(errors='replace')[:320]}")


def install():
    path = _path()
    if path.is_symlink() or (path.exists() and not _managed(path)):
        raise ValidationError(f"Existing login job preserved: {path}. Do not run two watchers.")
    job = _check_account(path)
    definition = _definition()
    if team_runtime.running():
        if path.is_file() and path.read_bytes() == definition:
            return status()
        raise ValidationError("Service active. Uninstall when idle before switching Python environments.")
    if job is not None:
        raise ValidationError("Existing login service preserved. Check team service status.")
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        (Path.home() / "Library/Logs/AgentMail").mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(definition)
    os.replace(f.name, path)
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        _run("launchctl", "bootstrap", domain, str(path))
    else:
        _run("systemctl", "--user", "daemon-reload")
        _run("systemctl", "--user", "enable", "--now", UNIT)
    deadline = time.monotonic() + 12
    while not team_runtime.running() and time.monotonic() < deadline:
        time.sleep(0.1)
    return status()


def uninstall():
    path = _path()
    if not path.exists():
        return status()
    if not _managed(path):
        raise ValidationError("Existing login job is not managed by this installer")
    _check_account(path)
    team_runtime.stop()
    deadline = time.monotonic() + 10
    while team_runtime.running() and time.monotonic() < deadline:
        time.sleep(0.1)
    if team_runtime.running():
        raise ValidationError("Finishing in-flight delivery. Run uninstall again after it completes.")
    if sys.platform == "darwin":
        job = f"gui/{os.getuid()}/{LABEL}"
        if _check_account(path) is not None:
            _run("launchctl", "bootout", job)
    else:
        _run("systemctl", "--user", "disable", "--now", UNIT)
    path.unlink()
    if sys.platform != "darwin":
        _run("systemctl", "--user", "daemon-reload")
    return status()
