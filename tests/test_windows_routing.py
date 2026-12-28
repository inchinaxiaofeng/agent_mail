"""Verified Git exchange across two disposable profiles. No network or real AI."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_mail import cli, codex_transport, desktop, live_platform, mailboxes as mb
from agent_mail import team_client, team_delivery, team_desktop
from agent_mail.exchange import Exchange


ME, PEER = "codex@alice", "human@bob"


class InboxRouting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.alice, self.bob = self.root / "用户 A", self.root / "用户 B"
        for folder in (self.alice, self.bob):
            live_platform.private_directory(folder)
        self.workspace = self.alice / "工作目录 演示"
        self.workspace.mkdir()
        self.hub, self.worker = str(uuid4()), str(uuid4())
        self.thread = {"id": self.hub, "cwd": str(self.workspace)}
        env = patch.dict(os.environ, HOME=str(self.alice), USERPROFILE=str(self.alice),
                         AGENT_MAIL_HOME="", AGENT_MAIL_AGENT="", CODEX_THREAD_ID=self.hub,
                         AMAIL_CODEX_BIN="unused")
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(Path.home(), self.alice)

    def command(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, 0 if ok else 1, err.getvalue() + out.getvalue())
        if ok:
            return json.loads(out.getvalue())

    def register(self, role, ok=True):
        return self.command("session", "register", "--desktop", "--as", "codex",
                            "--workspace", str(self.workspace), "--role", role, ok=ok)

    def test_powershell_command_uses_console_python_without_path_lookup(self):
        launch = self.root / "O'Brien & 用户" / "pythonw.exe"
        with patch.object(sys, "platform", "win32"), patch.object(sys, "executable", str(launch)):
            command = team_desktop._command()
        self.assertTrue(command.startswith("& '"))
        self.assertIn("O''Brien & 用户", command)
        self.assertIn("python.exe' -E", command)
        self.assertTrue(command.endswith("-X utf8 -m agent_mail"))

    def test_register_verifies_original_thread_before_initializing(self):
        with patch.object(codex_transport, "stdio_server") as connect:
            server = connect.return_value.__enter__.return_value
            for change in (dict(id=self.worker), dict(cwd=str(self.alice)),
                           dict(path=str(self.alice / "archived_sessions" / "old.jsonl")),
                           dict(canAcceptDirectInput=False)):
                server.rpc.return_value = {"thread": dict(self.thread, **change)}
                self.register("router", ok=False)
                self.assertFalse((self.alice / ".agent_mail").exists())
            server.rpc.return_value = {"thread": self.thread}
            self.assertEqual(self.register("router")["session_id"], self.hub)
            server.rpc.assert_called_with("thread/read", threadId=self.hub, includeTurns=False)
            server.send.assert_not_called()
        core = team_desktop.registry()
        self.assertTrue(live_platform.private_file(core.path))
        self.assertEqual(core.hub(), self.hub)
        self.assertEqual(Path(core.sessions()[self.hub]["workspace"]), self.workspace)

    @contextmanager
    def peer(self):
        with patch.dict(os.environ, HOME=str(self.bob), USERPROFILE=str(self.bob),
                        CODEX_THREAD_ID=""), patch.object(team_client, "github_user", return_value="bob"):
            self.assertEqual(Path.home(), self.bob)
            yield

    def mount_pair(self, replies_only=False):
        remote = self.root / "repo.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        original = Exchange.__init__

        def local(exchange, *args):
            original(exchange, *args)
            exchange.url = remote.as_posix()

        for p in (patch.object(Exchange, "__init__", local), patch("agent_mail.exchange.private"),
                  patch("agent_mail.publish.WINDOW", 0),
                  patch.object(team_client, "github_user", return_value="alice")):
            p.start()
            self.addCleanup(p.stop)
        result = team_client.mount("work", "org/mail", 1, "alice", create=True)
        self.assertFalse(mb.get("work")["local_agents"])
        self.command("team", "register", "work", "codex", "--adapter", "codex-desktop")
        self.assertEqual(mb.get("work")["local_agents"], [ME])
        with self.peer():
            team_client.mount("work", "org/mail", 1, "bob", result["store_id"])
        team_client.refresh("work")
        self.register("router")
        with patch.dict(os.environ, CODEX_THREAD_ID=self.worker):
            if replies_only:
                self.command("session", "register", "--desktop", "--as", "codex",
                             "--workspace", str(self.workspace), "--replies-only")
            else:
                self.register("worker")
        self.command("team", "desktop", "work", "--as", ME)

    def test_signed_inbox_routes_only_needed_turns(self):
        # The processes behind both server connections are stubbed. All mail,
        # registration, filtering, local Git, signatures, and ledgers are real.
        with patch.object(codex_transport, "stdio_server") as connect, \
                patch.object(codex_transport, "private_server") as deliver:
            reader = connect.return_value.__enter__.return_value
            reader.rpc.side_effect = lambda method, threadId, **kw: {
                "thread": dict(self.thread, id=threadId)
            }
            server = deliver.return_value.__enter__.return_value
            server.check.return_value = "before"
            self.mount_pair()
            team_client.refresh("work")
            deliver.assert_not_called()
            with self.peer():
                peer = mb.open_box(mb.get("work"))
                news = peer.send_message(PEER, ["all@all"], "广播", "上线", msg_type="note")
                peer.send_message(PEER, [ME], "通知", "进度正常", msg_type="note")
            team_client.refresh("work")
            server.send.assert_called_once()
            sid, _, prompt = server.send.call_args.args
            self.assertEqual(sid, self.hub)
            self.assertIn(news["id"], prompt)
            self.assertNotIn("上线", prompt)
            server.send.reset_mock()

            with patch.dict(os.environ, CODEX_THREAD_ID=self.worker):
                sent = self.command("--mailbox", "work", "send", "--from", ME, "--to", PEER,
                                    "--subject", "问题", "--type", "question",
                                    "--expects-reply", "--body", "几项通过？", "--confirm")
            self.assertEqual(sent["delivery"], "verified")
            with self.peer():
                team_client.refresh("work")
                for body in ("收到", "五项全部通过", "补充说明"):
                    peer.send_message(PEER, [ME], "", body, msg_type="note", reply_to=sent["id"])
            team_client.refresh("work")
            team_client.refresh("work")
            self.assertEqual(server.send.call_count, 1)
            sid, _, prompt = server.send.call_args.args
            self.assertEqual(sid, self.worker)
            self.assertNotIn("五项全部通过", prompt)

            with self.peer():
                question = peer.send_message(PEER, [ME], "新问题", "待分配", msg_type="question",
                                             repo="org/project")
            team_client.refresh("work")
            self.assertEqual(server.send.call_args.args[0], self.hub)
            self.assertIn(question["id"], server.send.call_args.args[2])
            self.command("team", "delegate", "work", "--as", ME,
                         "--message", question["id"], "--to", self.worker)
            box = mb.get("work")
            store = mb.open_box(box)
            team_client._route_verified(box, store)
            self.assertEqual(server.send.call_args.args[0], self.worker)
            answer = store.send_message(ME, [PEER], "", "项目进度已更新", reply_to=question["id"])
            with self.peer():
                team_client.refresh("work")
                again = peer.send_message(PEER, [ME], "", "追加问题", msg_type="question",
                                          repo="org/project", reply_to=answer["id"])
            server.check.side_effect = codex_transport.Busy
            team_client.refresh("work")
            self.assertEqual(server.send.call_count, 3)
            self.assertIn("retry_at", json.loads((store.tmp_dir / "last-route.json").read_bytes()))
            server.check.side_effect = None
            team_client._route_verified(box, store)
            self.assertEqual(server.send.call_args.args[0], self.worker)
            self.assertIn(again["id"], server.send.call_args.args[2])
            with self.peer():
                peer.send_message(PEER, [ME], "", "另一项目", msg_type="question",
                                  repo="org/other", reply_to=answer["id"])
            team_client.refresh("work")
            team_client.refresh("work")
            self.assertEqual([c.args[0] for c in server.send.call_args_list],
                             [self.worker, self.hub, self.worker, self.worker, self.hub])
            self.assertTrue(live_platform.private_file(mb.config().parent / "receivers.sqlite3"))
            view = team_delivery.VerifiedInbox(store, ME)
            self.assertFalse(view.read_message(again["id"], agent_id=ME)["is_read"])
            item = view.messages[again["id"]][0]
            cfg = box["codex_router"]
            with team_delivery._database() as db:
                def assigned(candidate, identity=ME, repo=box["store_id"], config=cfg):
                    return team_desktop._assigned_worker(db, (repo, identity), view, candidate, config)
                self.assertEqual(assigned(item), self.worker)
                self.assertIsNone(assigned(item, identity="codex@other"))
                self.assertIsNone(assigned(item, repo="other"))
                self.assertIsNone(assigned(item, config={"since": 1e12}))
                self.assertIsNone(assigned(replace(item, from_agent="someone@else")))
                self.assertIsNone(assigned(replace(item, reply_to=None)))
                with patch.object(view, "unchanged", return_value=False):
                    with self.assertRaises(mb.ValidationError):
                        assigned(item)
