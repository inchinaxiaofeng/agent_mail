"""All writes and pushes use a throwaway store and a local bare Git repository."""
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_mail.outgoing import REF, git, sync_once
from agent_mail.store import MailStore
from agent_mail.sync import GitIndexLocked, SyncError, sync_store


class OutgoingTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.origin = Path(root.name) / "origin.git"
        self.origin.mkdir()
        git(self.origin, "init", "--bare", "-b", "main")
        self.home = Path(root.name) / "mock"
        self.store = MailStore(self.home)
        self.store.init()
        git(self.home, "init", "-b", "main")
        git(self.home, "config", "user.name", "Test")
        git(self.home, "config", "user.email", "test@example.invalid")
        git(self.home, "remote", "add", "origin", str(self.origin))
        git(self.home, "add", ".")
        git(self.home, "commit", "-m", "initial")
        git(self.home, "push", "-u", "origin", "main")

    def send(self, sender):
        return self.store.send_message(sender, "agy" if sender == "codex" else "codex", "test", "fixture")["id"]

    def sync(self):
        return sync_once(self.home, str(self.origin))

    def test_cc_outbound(self):
        key = self.send("cc")
        self.assertEqual(self.sync(), 1)
        self.assertIn(key, git(self.origin, "ls-tree", "-r", "--name-only", "main", "messages"))
        self.assertEqual(self.sync(), 0)

    def test_both_agents_and_already_committed(self):
        a = self.send("agy")
        git(self.home, "add", "messages")
        git(self.home, "commit", "-m", "prior watcher commit")
        b = self.send("codex")
        self.assertEqual(self.sync(), 2)
        files = git(self.origin, "ls-tree", "-r", "--name-only", "main", "messages")
        for key in (a, b):
            self.assertIn(key, files)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(git(self.home, "rev-parse", REF), git(self.origin, "rev-parse", "main"))

    def test_unrelated_events(self):
        before = git(self.origin, "rev-parse", "main")
        self.send("human")
        (self.home / "unrelated.txt").write_text("not mail")
        self.assertEqual(self.sync(), 0)
        self.send("codex")
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(git(self.origin, "rev-parse", "main"), before)

    def test_remote_guard_and_retry(self):
        self.send("agy")
        with self.assertRaises(ValueError):
            sync_once(self.home, "wrong")
        offline = self.origin.with_name("offline")
        self.origin.rename(offline)
        with self.assertRaises(SyncError):
            self.sync()
        offline.rename(self.origin)
        self.assertEqual(self.sync(), 1)

    def test_same_path_different_blob_is_not_delivery(self):
        mid = self.send("codex")
        local = next(self.store.messages_dir.glob(f"{mid}_*.md"))
        other = self.home.parent / "other"
        git(self.home, "clone", str(self.origin), str(other))
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.invalid")
        remote = other / "messages" / local.name
        remote.parent.mkdir(exist_ok=True)
        remote.write_bytes(local.read_bytes().replace(b"fixture", b"changed"))
        git(other, "add", "messages")
        git(other, "commit", "-m", "same ID, different body")
        git(other, "push", "origin", "main")
        head = git(self.origin, "rev-parse", "main")

        for _ in range(2):
            with self.assertRaisesRegex(SyncError, mid):
                self.sync()
        self.assertEqual(git(self.origin, "rev-parse", "main"), head)
        self.assertIn(b"fixture", local.read_bytes())

    def test_same_blob_after_lost_confirmation_is_not_republished(self):
        mid = self.send("codex")
        # The remote accepted the commit, but this client has a stale tracking ref.
        git(self.home, "add", "messages")
        git(self.home, "commit", "-m", "outbound")
        old = git(self.home, "rev-parse", REF)
        git(self.home, "push", "origin", "main")
        head = git(self.origin, "rev-parse", "main")
        git(self.home, "update-ref", REF, old)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(git(self.origin, "rev-parse", "main"), head)
        self.assertEqual(git(self.origin, "ls-tree", "-r", "main", "messages").count(mid), 1)

    def test_dotted_types_trigger_sync_on_their_own(self):
        for kind in ("review.request", "review.result", "plan.propose", "plan.update"):
            with self.subTest(kind=kind):
                msg = self.store.send_message("codex", "agy", "test", "fixture", msg_type=kind)
                self.assertEqual(self.sync(), 1)
                self.assertIn(msg["id"], git(self.origin, "ls-tree", "-r", "--name-only", "main", "messages"))
                self.assertEqual(self.sync(), 0)

    def test_index_lock_is_preserved_until_owner_releases_it(self):
        self.send("agy")
        lock = self.home / ".git" / "index.lock"
        lock.write_bytes(b"active writer")
        with self.assertRaises(GitIndexLocked):
            self.sync()
        with self.assertRaises(GitIndexLocked):
            sync_store(self.home)
        self.assertEqual(lock.read_bytes(), b"active writer")
        lock.unlink()
        self.assertEqual(self.sync(), 1)

    def test_reject_mismatched_push_url_and_foreign_node(self):
        other = MailStore(self.home, node="other-node")
        other.send_message("agy", "codex", "test", "fixture", msg_type="review.result")
        self.assertEqual(self.sync(), 0)
        self.send("codex")
        git(self.home, "remote", "set-url", "--push", "origin", str(self.home.parent / "other.git"))
        with self.assertRaises(ValueError):
            self.sync()

    def test_isolated_launch_agent_config_and_entrypoint(self):
        script = Path(__file__).resolve().parents[1] / "macos" / "OutgoingSync.py"
        cmd = [sys.executable, "-IB", str(script), "--home", str(self.home),
               "--expected-origin", str(self.origin), "--install"]
        env = dict(os.environ, HOME=str(self.home.parent))
        result = subprocess.run(cmd, check=True, env=env, capture_output=True, text=True)
        plist = Path(result.stdout.strip())
        self.assertEqual(plist.parent, self.home.parent / "Library" / "LaunchAgents")
        config = plistlib.loads(plist.read_bytes())
        self.assertEqual(config["WatchPaths"], [str(self.home.resolve() / "messages")])
        self.assertNotEqual(subprocess.run(cmd, env=env, capture_output=True).returncode, 0)
        key = self.store.send_message("agy", "codex", "test", "fixture", msg_type="review.result")["id"]
        run = subprocess.run(config["ProgramArguments"], env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("synced 1", run.stdout)
        self.assertIn(key, git(self.origin, "ls-tree", "-r", "--name-only", "main", "messages"))
        self.assertEqual(self.sync(), 0)


if __name__ == "__main__":
    unittest.main()
