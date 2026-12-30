"""Install Agent Mail and start per-user automatic team sync (no administrator needed)."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-service", action="store_true", help="Install only, without login startup")
    args = parser.parse_args()
    if sys.version_info < (3, 9):
        parser.error("Python 3.9 or later required")
    if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0 and not args.no_service:
        parser.error("Run as the desktop user, without sudo")
    src = Path(__file__).resolve().parent
    py = [sys.executable, "-E", "-X", "utf8", "-m"]
    print("Installing Agent Mail" + ("" if args.no_service else " + background team sync at sign-in"), flush=True)
    try:
        subprocess.run([*py, "pip", "install", ".[desktop]"], cwd=src, check=True)
    except subprocess.CalledProcessError:
        print(
            "Warning: optional desktop dependencies (including cryptography) failed to install; "
            "falling back to base install (team signing will use openssl CLI if cryptography is absent).",
            file=sys.stderr,
            flush=True,
        )
        subprocess.run([*py, "pip", "install", "."], cwd=src, check=True)
    if not args.no_service:
        # Verify the installed package independently of the current source tree.
        with tempfile.TemporaryDirectory() as workdir:
            subprocess.run([*py, "agent_mail", "team", "service", "install"], cwd=workdir, check=True)
    print("Run python -m agent_mail web --open to connect a team mailbox.")


if __name__ == "__main__":
    main()
