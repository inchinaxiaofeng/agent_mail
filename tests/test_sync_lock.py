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


class TestWriteDuringSync(unittest.TestCase):
    """An ack landing between sync's commit and its pull must not break the pull."""

    def test_cursor_change_between_commit_and_pull_is_kept(self) -> None:
        from unittest import mock

        from agent_mail import sync as sync_mod
        from agent_mail.store import MailStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            home = root / "mail"
            other = root / "other"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True, env=_env())
            _amail(home, "init", "--git", "--remote", str(remote), "--branch", "main")
            _amail(home, "register", "--agent", "cc")
            sent = MailStore(home).send_message(from_agent="agy", to=["cc"], subject="s", body="b")
            MailStore(home).mark_messages("cc", [sent["id"]], read=True)
            self.assertEqual(_amail(home, "sync").returncode, 0)
            # Another machine pushes, so the next pull has something to rebase onto.
            _amail(other, "init", "--git", "--remote", str(remote), "--branch", "main")
            _amail(other, "send", "--from", "agy", "--to", "cc", "--subject", "x", "--body", "b")
            self.assertEqual(_amail(other, "sync").returncode, 0)

            real_run_git = sync_mod._run_git

            def run_git(git_home, args, check=True):
                if args[:1] == ["pull"]:
                    MailStore(home).mark_messages("cc", [sent["id"]], ack=True)
                return real_run_git(git_home, args, check=check)

            with mock.patch.object(sync_mod, "_run_git", side_effect=run_git):
                sync_mod.sync_store(home=home, pull_only=True)

            inbox = MailStore(home).list_inbox("cc", limit=0)
            acked = {m["id"]: m["is_acked"] for m in inbox}
            self.assertTrue(acked[sent["id"]])


class TestGitTimeout(unittest.TestCase):
    """A remote that never answers must fail fast and release the sync lock."""

    def test_hung_remote_times_out_and_releases_lock(self) -> None:
        import time
        from unittest import mock

        from agent_mail.sync import SyncError, sync_store

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "mail"
            _amail(home, "init", "--git")
            subprocess.run(
                ["git", "-C", str(home), "remote", "add", "origin", "ssh://hung.invalid/x.git"],
                check=True, env=_env(),
            )
            marker = f"amail_git_timeout_test_{os.getpid()}"
            hang = {
                "GIT_SSH_COMMAND": f"sh -c 'sleep 60 # {marker}' --",
                "AGENT_MAIL_GIT_TIMEOUT": "2",
            }
            with mock.patch.dict(os.environ, hang):
                for _ in range(2):  # the second call would block if the lock leaked
                    start = time.monotonic()
                    with self.assertRaisesRegex(SyncError, "timed out"):
                        sync_store(home=home)
                    self.assertLess(time.monotonic() - start, 10)
            leftover = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True)
            self.assertEqual(leftover.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
