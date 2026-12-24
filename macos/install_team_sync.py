"""Install the current user's timer for enabled, opt-in team workspaces."""

import os
import plistlib
import subprocess
import tempfile
from pathlib import Path

LABEL = "local.agent-mail.team-sync"


def main():
    home = Path.home()
    tool = Path(__file__).resolve().parents[1] / "bin" / "amail"
    dst = home / "Library" / "LaunchAgents" / (LABEL + ".plist")
    dst.parent.mkdir(exist_ok=True, parents=True)
    log = home / "Library" / "Logs" / "AgentMail"
    log.mkdir(mode=0o700, exist_ok=True, parents=True)
    path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    job = {
        "Label": LABEL,
        "RunAtLoad": True,
        "StartInterval": 180,
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "Umask": 0o077,
        "EnvironmentVariables": {"PATH": path, "HOME": str(home)},
        "ProgramArguments": [
            "/usr/bin/python3",
            "-I",
            "-B",
            str(tool),
            "team",
            "daemon",
            "--once",
        ],
        "StandardOutPath": str(log / "team-sync.log"),
        "StandardErrorPath": str(log / "team-sync.err"),
    }
    domain = "gui/" + str(os.getuid())
    with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as f:
        plistlib.dump(job, f)
    os.replace(f.name, dst)
    if not subprocess.run(
        ["launchctl", "print", domain + "/" + LABEL], capture_output=True, check=False
    ).returncode:
        subprocess.run(["launchctl", "bootout", domain + "/" + LABEL], check=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(dst)], check=True)
    print(dst)


if __name__ == "__main__":
    main()
