"""Install the current user's timer for enabled, opt-in team workspaces."""

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

LABEL = "local.agent-mail.team-sync"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="append", default=[], help="Adaptive checks for this team alias")
    args = parser.parse_args()
    home = Path.home()
    tool = Path(__file__).resolve().parents[1] / "bin" / "amail"
    dst = home / "Library" / "LaunchAgents" / (LABEL + ".plist")
    dst.parent.mkdir(exist_ok=True, parents=True)
    log = home / "Library" / "Logs" / "AgentMail"
    log.mkdir(mode=0o700, exist_ok=True, parents=True)
    path = f"{home / '.local' / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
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
    if args.live:
        boxes = json.loads((home / ".config/agent-mail/mailboxes.json").read_text())
        job.pop("StartInterval")
        # Live requests have a wall-clock model timeout. Background QoS can
        # starve the interpreter and its child even before inference begins.
        job.pop("ProcessType")
        job["KeepAlive"] = True
        job["ProgramArguments"].remove("--once")
        for alias in args.live:
            box = boxes.get(alias, {})
            sid = box.get("store_id", "")
            if not (re.fullmatch("[0-9A-HJKMNP-TV-Z]{26}", sid) and box.get("autosync")
                    and box.get("enabled") and "@" in box.get("me", "")):
                parser.error("Enable team sync first")
            if box.get("codex_router"):
                # Isolated mode does not see packages installed in the user site.
                check = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", "from websocket import create_connection"],
                    capture_output=True,
                )
                if check.returncode:
                    parser.error("Desktop routing needs a Python environment with websocket-client")
                job["ProgramArguments"][0] = sys.executable
                cli = os.environ.get("AMAIL_CODEX_BIN")
                if cli:
                    if not Path(cli).is_absolute() or not os.access(cli, os.X_OK):
                        parser.error("AMAIL_CODEX_BIN must be an executable absolute path")
                    job["EnvironmentVariables"]["AMAIL_CODEX_BIN"] = cli
            job["ProgramArguments"].extend(["--live", alias])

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
