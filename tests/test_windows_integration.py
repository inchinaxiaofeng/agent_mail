"""Two real Codex threads and a managed daemon using local Git and a loopback model."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_mail import codex_transport, mailboxes, team_client, team_delivery, team_runtime
from tests import test_windows_routing as routing
from tests.test_windows_transport import _CodexHome, _Model

# Only substitute the GitHub origin and its visibility query, as in mount_pair().
# Run the Windows pipe transport on POSIX too when explicitly testing a local CLI.
_DAEMON = """
import os, sys
from agent_mail import cli, codex_transport, exchange
original = exchange.Exchange.__init__
def local(self, *args):
    original(self, *args)
    self.url = sys.argv[1]
exchange.Exchange.__init__ = local
exchange.private = lambda *args, **kwargs: None
if os.name != 'nt':
    codex_transport.private_server = codex_transport.stdio_server
sys.exit(cli.main(['team', 'daemon', '--auto']))
"""


@unittest.skipUnless(os.getenv("AMAIL_TEST_CODEX_BIN"), "requires an isolated Codex CLI")
class ManagedDelivery(unittest.TestCase):
    def setUp(self):
        self.exe = Path(os.environ["AMAIL_TEST_CODEX_BIN"])
        self.assertTrue(self.exe.is_absolute() and self.exe.is_file())
        self.mail = routing.InboxRouting()
        # Attach cleanups to this test so failures cannot disappear in a
        # second TestCase's private outcome.
        self.mail.addCleanup = self.addCleanup
        with patch.object(routing.tempfile, "TemporaryDirectory", _CodexHome):
            self.mail.setUp()
        if os.name == "nt":
            self.mail.workspace = Path(__file__).resolve().parent
        model = self.model = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
        model.calls = 0
        self.addCleanup(model.server_close)
        threading.Thread(target=model.serve_forever, daemon=True).start()
        self.addCleanup(model.shutdown)
        home = self.mail.alice
        codex = home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text(
            'model_provider = "fixture"\nmodel = "test-only"\n'
            'check_for_update_on_startup = false\n[model_providers.fixture]\n'
            f'name = "test-only"\nbase_url = "http://127.0.0.1:{model.server_port}/v1"\n'
            'wire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n'
            '[analytics]\nenabled = false\n', encoding="utf-8",
        )
        env = {k: os.environ[k] for k in (
            "PATH", "PATHEXT", "LANG", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR",
            "PROGRAMFILES", "PROGRAMDATA", "USERNAME", "COMPUTERNAME", "TEMP", "TMP", "TMPDIR",
        ) if k in os.environ}
        env.update(HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(codex),
                   APPDATA=str(home), LOCALAPPDATA=str(home), AMAIL_CODEX_BIN=str(self.exe))
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)

    def seed(self, role):
        with codex_transport.stdio_server(self.exe) as server:
            sid = server.rpc("thread/start", cwd=str(self.mail.workspace),
                             approvalPolicy="never", sandbox="read-only")["thread"]["id"]
            server.rpc("turn/start", threadId=sid, input=[{"type": "text", "text": role}])
            for _ in range(100):
                time.sleep(0.2)
                try:
                    turn = server.last(sid)
                except RuntimeError:
                    continue  # The initial turn may not be persisted yet.
                if turn.get("completedAt"):
                    self.assertEqual(turn["status"], "completed")
                    return sid
        self.fail("Initial Codex turn never finished")

    def sync(self, child, tmp):
        # Advance just the poll deadline. Both import and delivery run in the
        # background child. No manual refresh on the receiving profile.
        sync, route = tmp / "last-sync.json", tmp / "last-route.json"
        # Desktop registration invalidates the routing marker before the first poll.
        previous = route.stat().st_mtime_ns if route.exists() else None
        sync.unlink()
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            self.assertIsNone(child.poll(), "Daemon exited before import")
            if sync.exists() and route.exists() and route.stat().st_mtime_ns != previous:
                self.assertTrue(team_runtime.running())
                return json.loads(route.read_bytes())["route_states"]
            time.sleep(0.2)
        log = mailboxes.config().parent / "background" / "team-sync.log"
        self.fail(log.read_text(encoding="utf-8")[-800:] if log.exists() else "Daemon timeout")

    def test_signed_mail_reaches_each_intended_session_once(self):
        mail = self.mail
        mail.hub, mail.worker = self.seed("router"), self.seed("worker")
        self.assertNotEqual(mail.hub, mail.worker)
        os.environ["CODEX_THREAD_ID"] = mail.hub
        mail.mount_pair(replies_only=True)
        with patch.dict(os.environ, CODEX_THREAD_ID=mail.worker):
            sent = mail.command("--mailbox", "work", "send", "--from", routing.ME,
                                "--to", routing.PEER, "--subject", "核查", "--type", "question",
                                "--expects-reply", "--body", "通过几项？", "--confirm")
        self.assertEqual(sent["delivery"], "verified")
        self.assertEqual(self.model.calls, 2)
        tmp = mailboxes.open_box(mailboxes.get("work")).tmp_dir
        with self.mail.peer():
            team_client.refresh("work")
            peer = mailboxes.open_box(mailboxes.get("work"))
            news = peer.send_message(routing.PEER, ["all@all"], "广播", "上线", msg_type="note")
            peer.send_message(routing.PEER, [routing.ME], "", "收到", reply_to=sent["id"])
            answer = peer.send_message(routing.PEER, [routing.ME], "", "五项全部通过",
                                       msg_type="note", reply_to=sent["id"])
            question = peer.send_message(routing.PEER, [routing.ME], "新问题", "待分配",
                                         msg_type="question")
        child_env = os.environ.copy()
        child_env.pop("CODEX_THREAD_ID")
        args = [sys.executable, "-B", "-X", "utf8", "-c", _DAEMON,
                (mail.root / "repo.git").as_posix()]
        with subprocess.Popen(args, env=child_env) as process:
            try:
                states = self.sync(process, tmp)
                self.assertEqual(states.get("completed"), 2, states)
                self.assertEqual(states.get("triaged"), 1, states)
                self.assertEqual(self.model.calls, 5)
                self.sync(process, tmp)
                self.assertEqual(self.model.calls, 5)
            finally:
                team_runtime.stop()
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            self.assertEqual(process.returncode, 0)
        with team_delivery._database() as db, codex_transport.stdio_server(self.exe) as server:
            for mid, sid in ((answer["id"], mail.worker), (question["id"], mail.hub), (news["id"], mail.hub)):
                row = db.execute("SELECT session FROM deliveries WHERE message_id=?", (mid,)).fetchone()
                self.assertEqual(row["session"], sid)
                turns = server.rpc("thread/turns/list", threadId=sid, limit=5, itemsView="full")["data"]
                self.assertEqual(len(turns), 3 if sid == mail.hub else 2)
                self.assertTrue(all(t["status"] == "completed" for t in turns))
                prompts = [part["text"] for turn in turns for item in turn["items"]
                           if item["type"] == "userMessage" for part in item["content"]
                           if part["type"] == "text" and mid in part["text"]]
                self.assertEqual(len(prompts), 1)
                self.assertIn(mid, prompts[0])
                self.assertNotIn("五项全部通过", prompts[0])
                self.assertNotIn("待分配", prompts[0])
                self.assertNotIn("上线", prompts[0])
