"""Native Windows private-state regressions; temporary users, no network or Desktop launch."""
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock


@unittest.skipUnless(sys.platform == "win32", "Requires native Windows private-file checks")
class WindowsPrivateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agent-mail-private-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile, self.home, scratch = [self.root / n for n in ("profile", "internal", "scratch")]
        for folder in (self.profile, self.home, scratch):
            folder.mkdir(mode=0o700)
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH", "ProgramFiles")
               if k in os.environ}
        env.update(HOME=str(self.profile), USERPROFILE=str(self.profile),
                   AGENT_MAIL_HOME=str(self.home), TEMP=str(scratch), TMP=str(scratch))
        for patcher in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(tempfile, "tempdir", str(scratch)),
            mock.patch.object(sys, "dont_write_bytecode", True),
            mock.patch("socket.getaddrinfo", side_effect=AssertionError("Network forbidden")),
            mock.patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")),
            mock.patch("socket.socket.connect_ex", side_effect=AssertionError("Network forbidden")),
            mock.patch("socket.socket.sendto", side_effect=AssertionError("Network forbidden")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertTrue(Path.home().resolve().is_relative_to(self.root))
        self.assertEqual(Path.home(), self.profile)
        from agent_mail import _winfiles, mailboxes, team_delivery, team_signing
        from agent_mail.desktop import Desktop
        from agent_mail.store import MailStore, ValidationError
        self.wf, self.mb, self.td, self.signing = _winfiles, mailboxes, team_delivery, team_signing
        self.Desktop, self.MailStore, self.ValidationError = Desktop, MailStore, ValidationError

    def test_windows_git_transport_keeps_programdata_not_overrides(self):
        from agent_mail.exchange import transport_env
        import subprocess

        # 只有 Windows 自带的 OpenSSH 依赖该变量。-V 不访问网络或用户密钥。
        data = self.root / 'ProgramData'
        data.mkdir()
        with mock.patch.dict(os.environ, PROGRAMDATA=str(data), GIT_SSH_COMMAND='unused',
                             AMAIL_TOKEN_TEST='unused'):
            env = transport_env()
        self.assertEqual(env.get('PROGRAMDATA'), str(data))
        self.assertNotIn('GIT_SSH_COMMAND', env)
        self.assertNotIn('AMAIL_TOKEN_TEST', env)
        ssh = Path(env['SYSTEMROOT']) / 'System32' / 'OpenSSH' / 'ssh.exe'
        if ssh.is_file():
            version = subprocess.run([str(ssh), '-V'], env=env, stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=5)
            self.assertEqual(version.returncode, 0)

    def test_missing_readonly_account_key_creates_nothing(self):
        before = set(self.root.rglob("*"))
        with self.assertRaises(self.ValidationError):
            self.signing.account_key("alice", create=False)
        self.assertEqual(set(self.root.rglob("*")), before)

    def test_concurrent_key_creation_and_native_signature_roundtrip(self):
        from agent_mail.models import Message
        barrier = threading.Barrier(4, timeout=10)

        def create(_):
            barrier.wait()
            return self.signing.account_key("alice")

        with ThreadPoolExecutor(4) as pool:
            pairs = list(pool.map(create, range(4)))
        self.assertEqual(len({pub for _, pub in pairs}), 1)
        self.assertEqual(len({key for key, _ in pairs}), 1)
        sid = "0" * 26
        message = Message.from_dict(dict(id=sid, type="note", **{"from": "cc@alice"},
                                        to=["human@bob"], created_at="2026-12-25T00:00:00Z"),
                                    body="Temporary local signature test")
        self.assertEqual(self.signing.sign(sid, message, create_key=False), pairs[0][1])
        self.assertEqual(self.signing.verify(sid, message), pairs[0][1])

    def test_file_and_directory_chain_stay_pinned_until_reader_finishes(self):
        parent = self.profile / "state"
        folder = parent / "signing"
        folder.mkdir(parents=True, mode=0o700)
        path = folder / "fixture"
        with self.wf.private_directory(folder), self.wf.signing_file(path, lambda: b"fixture"):
            self.assertEqual(path.read_bytes(), b"fixture")
            for item in (path, folder, parent):
                with self.subTest(item=item.name):
                    with self.assertRaises(OSError) as denied:
                        item.rename(item.with_name("moved"))
                    self.assertIn(denied.exception.winerror, (5, 32, 33))
        # A leaked handle would keep blocking legitimate changes after use.
        for item in (path, folder, parent):
            moved = item.rename(item.with_name("moved"))
            moved.rename(item)

    def test_untrusted_temp_file_is_refused_before_generating_private_data(self):
        path = self.profile / "fixture"
        generate = mock.Mock(return_value=b"fixture")
        with self.wf.private_directory(self.profile), mock.patch.object(self.wf, "_PRIVATE", set()):
            with self.assertRaisesRegex(PermissionError, "unexpected access grant"):
                with self.wf.signing_file(path, generate):
                    self.fail("Unexpected ACL was accepted")
        generate.assert_not_called()
        self.assertFalse(list(self.profile.iterdir()))

    def test_two_database_connections_and_sidecar_refusal(self):
        path = self.profile / "test.sqlite3"
        with closing(self.wf.database(path)) as writer:
            writer.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
            with writer:
                writer.execute("INSERT INTO items VALUES(1)")
                with closing(self.wf.database(path, readonly=True)) as reader:
                    self.assertEqual(reader.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
            with closing(self.wf.database(path)) as other:
                self.assertEqual(other.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)
        os.link(path, self.profile / "another.sqlite3-wal")
        with self.assertRaises(PermissionError):
            with closing(self.wf.database(self.profile / "another.sqlite3")):
                self.fail("Hardlinked sidecar accepted")

    def test_hardlinked_key_is_refused_and_never_replaced(self):
        key, public = self.signing.account_key("alice")
        alias = self.root / "key-link"
        os.link(key, alias)
        with self.assertRaises(PermissionError):
            self.signing.account_key("alice")
        alias.unlink()
        self.assertEqual(self.signing.account_key("alice", create=False)[1], public)

    def test_directory_acl_refusal_propagates_without_creating_a_key(self):
        # Denial injection only: never grant access or weaken an actual ACL.
        with mock.patch.object(self.wf, "_check_acl",
                               side_effect=PermissionError("Simulated extra access grant")) as check:
            with self.assertRaises(PermissionError):
                with self.wf.private_directory(self.profile):
                    self.fail("Unsafe directory accepted")
            with self.assertRaises(PermissionError):
                self.signing.account_key("denied")
            self.assertEqual(check.call_count, 2)
        self.assertFalse((self.mb.config().parent / "signing" / "denied.pem").exists())

    def test_session_registration_database_scope_and_hardlink_refusal(self):
        expected = set()
        identities = ["cc@alice", "bot@alice"]
        for number, alias in enumerate(("one", "two"), 1):
            box = self.mb.bind(alias, "example/" + alias, str(number), "human@alice",
                               identities, local_agents=identities)
            for identity in identities:
                result = self.td.register(box, identity, "same", "session", default=True, ttl=60)
                self.assertTrue(Path(result["workspace"]).is_relative_to(self.root))
                expected.add((box["store_id"], identity, "same"))
            self.assertEqual(self.td.presence(box), dict.fromkeys(identities, "online"))
        path = self.mb.config().parent / "receivers.sqlite3"
        with self.td._database() as db:
            self.assertEqual({tuple(r) for r in db.execute("SELECT store,identity,session FROM receivers")},
                             expected)
            self.assertEqual(Path(db.execute("PRAGMA database_list").fetchone()[2]), path)
            self.assertEqual(db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)
        os.link(path, self.root / "database-link")
        with self.assertRaises(PermissionError):
            with self.td._database():
                self.fail("Hardlinked database accepted")

    def test_internal_desktop_real_wake_readonly_and_agent_isolation(self):
        store = self.MailStore(self.home, node="private-test")
        store.init()
        state = store.tmp_dir / "desktop"
        with self.assertRaises(self.ValidationError):
            self.Desktop(store, "codex", readonly=True)
        self.assertFalse(state.exists())
        core = self.Desktop(store, "codex")
        core.register("worker", self.profile)
        self.assertEqual(set(core.sessions()), {"worker"})
        self.assertEqual(self.Desktop(store, "agy").sessions(), {})
        old = 1_600_000_000_000_000_000
        os.utime(core.signal, ns=(old, old))
        core.notify()  # Exercise native SetFileTime, not a mocked clock or touch.
        self.assertGreater(core.signal.stat().st_mtime_ns, old)
        os.link(core.signal, self.root / "wake-link")
        with self.assertRaises(PermissionError):
            core.notify()
        before = set(state.iterdir())
        readonly = self.Desktop(store, "codex", readonly=True)
        self.assertEqual(readonly.sessions(), core.sessions())
        with closing(readonly.connect()) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("CREATE TABLE forbidden(x)")
        with self.assertRaises(FileNotFoundError):
            self.wf.database(state / "missing.sqlite3", readonly=True)
        self.assertEqual(set(state.iterdir()), before)


if __name__ == "__main__":
    unittest.main()
