from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_MAIL_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _amail(home: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(AMAIL_BIN), "--home", str(home), *args],
        capture_output=True, text=True, env=_env(),
    )


class TestConcurrentSync(unittest.TestCase):
    """Several processes syncing one store at once must all succeed."""

    def test_parallel_syncs_of_one_store_all_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            home = root / "mail"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True, env=_env())
            self.assertEqual(
                _amail(home, "init", "--git", "--remote", str(remote), "--branch", "main").returncode, 0
            )
            _amail(home, "register", "--agent", "cc")
            self.assertEqual(_amail(home, "sync").returncode, 0)

            procs = []
            for i in range(6):
                _amail(home, "send", "--from", "cc", "--to", "agy", "--subject", f"s{i}", "--body", "b")
                procs.append(subprocess.Popen(
                    [sys.executable, str(AMAIL_BIN), "--home", str(home), "sync"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env(),
                ))
            failures = []
            for proc in procs:
                out, err = proc.communicate(timeout=120)
                if proc.returncode != 0:
                    failures.append(err or out)
            self.assertEqual(failures, [])

            status = subprocess.run(
                ["git", "-C", str(home), "status", "--porcelain"],
                capture_output=True, text=True, env=_env(),
            )
            self.assertEqual(status.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
