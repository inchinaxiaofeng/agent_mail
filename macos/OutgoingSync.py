"""Run the optional outbound helper, or install its per-user launchd configuration."""
import argparse
import os
from pathlib import Path
import plistlib
import sys

SCRIPT = Path(__file__).resolve()
sys.path.insert(0, str(SCRIPT.parents[1]))
from agent_mail.outgoing import run, verify_target
from agent_mail.store import resolve_home

LABEL = "local.agent-mail.outgoing-sync"


def config(home, dest):
    log = str(home / "tmp" / "outgoing-sync.log")
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-I", "-B", str(SCRIPT),
                             "--home", str(home), "--expected-origin", dest],
        "WorkingDirectory": str(SCRIPT.parent),
        "EnvironmentVariables": {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        "WatchPaths": [str(home / "messages")],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "Umask": 0o077,
        "StandardErrorPath": log,
        "StandardOutPath": log,
    }


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-origin", required=True, help="Pinned mail remote URL without credentials")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--install", action="store_true", help="Write a new plist without loading it")
    args = parser.parse_args()
    home = resolve_home(args.home)
    if not args.install:
        return run(home, args.expected_origin)
    verify_target(home, args.expected_origin)
    (home / "tmp").mkdir(exist_ok=True)
    plist = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    plist.parent.mkdir(parents=True, exist_ok=True)
    with plist.open("xb") as stream:
        plistlib.dump(config(home, args.expected_origin), stream)
    print(plist)
    return 0


if __name__ == "__main__":
    sys.exit(main())
