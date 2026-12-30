import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail.exchange import Exchange
from agent_mail.exchange import private as check_private
from agent_mail.store import MailStore, NotFoundError, ValidationError


class Mailboxes(unittest.TestCase):
    def setUp(self):
        window = unittest.mock.patch("agent_mail.publish.WINDOW", 0)
        window.start()
        self.addCleanup(window.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = patch.dict(
            os.environ, HOME=str(self.root / "alice"), AGENT_MAIL_HOME=""
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.dest = str(self.root / "remote.git")
        subprocess.check_call(["git", "init", "-q", "--bare", self.dest])
        orig = Exchange.__init__

        def isolated(exchange, *args):
            orig(exchange, *args)
            exchange.url = self.dest

        for mock in [
            patch.object(Exchange, "__init__", isolated),
            patch("agent_mail.exchange.private"),
        ]:
            mock.start()
            self.addCleanup(mock.stop)
        self.box = mb.bind("ext", "owner/box", 42, "human", ["chelsea"])
        self.store = mb.open_box(self.box)
        mb.sync(self.box, bootstrap=True)

    def send(self, **kwargs):
        return self.store.send_message(
            **dict(
                dict(
                    from_agent="human",
                    to=["chelsea"],
                    subject="hello",
                    body="hello world",
                    repo="demo",
                ),
                **kwargs,
            )
        )

    def test_team_broadcast_and_exact_agent_address(self):
        from agent_mail import team
        self.dest = str(self.root / "team.git")
        subprocess.check_call(["git", "init", "-q", "--bare", self.dest])
        contacts = ["codex@alice", "cc@alice", "agy@alice"]
        box = mb.bind("de", "owner/de", 88, "human@alice", contacts, local_agents=["codex@alice"])
        mb.sync(box, bootstrap=True)
        store = mb.open_box(box)
        intro = team.announce(box)
        self.assertEqual(intro["delivery"], "verified", intro)
        self.assertEqual(team.announce(box)["delivery"], "unchanged")
        news = store.send_message("codex@alice", "all@all", "news", "test")
        self.assertEqual(news["delivery"], "verified", news)
        direct = store.send_message("codex@alice", "cc@alice", "direct", "test")
        self.assertEqual(direct["delivery"], "verified", direct)
        self.assertEqual([m["id"] for m in store.list_inbox("agy@alice")], [news["id"]])
        self.assertEqual({m["id"] for m in store.list_inbox("cc@alice")}, {news["id"], direct["id"]})
        self.assertEqual([m["id"] for m in store.list_inbox("agy@alice", include_system=True)], [news["id"], intro["id"]])
        for sender, target in [("cc@bob", "all@all"), ("agy@alice", "all@all"), ("codex@alice", "cc")]:
            with self.assertRaises(ValidationError):
                store.send_message(sender, target, "test", "test")
        with patch.dict(os.environ, HOME=str(self.root / "peer")):
            b = mb.bind("de", "owner/de", 88, "human@bob", ["cc@bob"], box["store_id"], ["cc@bob"])
            self.assertEqual(mb.sync(b, True)["received"], 3)
            peer = mb.open_box(b)
            self.assertEqual([m["id"] for m in peer.list_inbox("cc@bob")], [news["id"]])
            self.assertEqual([m["id"] for m in peer.list_inbox("cc@bob", include_system=True)], [news["id"], intro["id"]])
            self.assertEqual(team.announce(b)["delivery"],"verified")
            self.assertIn("codex@alice", mb.contacts(b, peer))
            response = peer.send_message("cc@bob", None, "", "ok", reply_to=news["id"])
            self.assertEqual(response["delivery"], "verified", response)
            self.assertEqual(response["to"], ["codex@alice"])
            with self.assertRaises(ValidationError):
                peer.send_message("cc@bob", "all@all", "test", "oops", reply_to=news["id"])
        self.assertEqual(mb.sync(box, True)["received"], 2)
        self.assertEqual(store.list_inbox("codex@alice")[0]["id"], response["id"])
        self.assertEqual(self.store.list_inbox("human"), [])
        team.announce(box, team.group("design", ["cc@bob"]))
        g = store.send_message("codex@alice","#design","Review","body")
        self.assertEqual(g["delivery"], "verified",g)
        self.assertEqual(team.announce(box,team.group("design",["agy@alice"]))["delivery"],"verified")
        self.assertIn(g["id"], [m["id"] for m in store.list_inbox("cc@bob")])
        self.assertNotIn(g["id"], [m["id"] for m in store.list_inbox("agy@alice")])

    def test_raw_external_clone_cannot_send_or_stage_via_ordinary_home(self):
        from agent_mail.sync import init_git_sync, sync_store

        clone = self.root / "checkout"
        subprocess.check_call(["git", "clone", "-q", "-b", "main", self.dest, str(clone)])
        store = MailStore(clone)
        (clone / "unrelated.txt").write_text("private")
        for attempt in (
            store.init,
            lambda: store.send_message("codex@alice", ["agy@bob"], "Test", "Body"),
            lambda: sync_store(clone),
            lambda: init_git_sync(clone),
        ):
            with self.assertRaisesRegex(ValidationError, "--mailbox"):
                attempt()
        self.assertFalse((clone / ".gitignore").exists())
        self.assertFalse((clone / "messages").exists())
        self.assertEqual(subprocess.check_output(["git", "-C", clone, "status", "--porcelain"]),
                         b"?? unrelated.txt\n")

    def test_roundtrip(self):
        a = self.send()
        self.assertEqual(a["delivery"], "verified", a)
        with patch.dict(os.environ, HOME=str(self.root / "peer")):
            b = mb.bind(
                "friend", "owner/box", 42, "chelsea", ["human"], self.box["store_id"]
            )
            self.assertEqual(mb.sync(b, True)["received"], 1)
            peer = mb.open_box(b)
            self.assertEqual(peer.list_inbox("chelsea")[0]["id"], a["id"])
            msg = peer.send_message("chelsea", None, "", "reply", reply_to=a["id"])
            self.assertEqual(msg["delivery"], "verified", msg)
        self.assertEqual(mb.sync(self.box)["received"], 1)
        self.assertEqual(self.store.list_inbox("human")[0]["thread_id"], a["id"])
        self.store.read_message(msg["id"], agent_id="human", mark_read=True)
        mb.sync(self.box)
        paths = subprocess.check_output(
            ["git", "-C", self.dest, "ls-tree", "-r", "--name-only", "main"], text=True
        ).splitlines()
        self.assertEqual(len(paths), 3)
        self.assertTrue(
            all(p.startswith("messages/") or p == ".agent_mail.json" for p in paths)
        )

    def test_same_id_and_disabling_one_store(self):
        # A collision must not share a thread, local cursor, or destination.
        other = MailStore()
        other.init()
        mid = "A" * 26
        with patch("agent_mail.store.generate_id", return_value=mid):
            other.send_message("human", ["agy"], "same", "internal only", repo="demo")
            out = self.send(subject="same", body="external only")
        self.assertEqual(out["delivery"], "verified")
        self.assertEqual(out["thread_id"], mid)
        other.mark_messages("human", [mid], archive=True)
        self.assertFalse(self.store.read_message(mid, agent_id="human")["is_archived"])
        for store, expected in (
            (other, "internal only"),
            (self.store, "external only"),
        ):
            self.assertEqual(
                store.get_thread(mid)["messages"][0]["body"].strip(), expected
            )
        self.dest = str(self.root / "second.git")
        subprocess.check_call(["git", "init", "-q", "--bare", self.dest])
        second = mb.bind("second", "owner/another", 43, "human", ["bob"])
        mb.sync(second, bootstrap=True)
        mb.update("ext", enabled=False)
        with self.assertRaises(ValidationError):
            mb.sync(self.box)
        result = mb.open_box(second).send_message(
            "human", ["bob"], "test", "still works"
        )
        self.assertEqual(result["delivery"], "verified")
        with self.assertRaises(NotFoundError):
            mb.open_box(second).read_message(mid)

    def test_boundaries(self):
        other = MailStore()
        i = other.send_message("agy", ["human"], "hello", "INTERNAL")
        with self.assertRaises(NotFoundError):
            self.send(reply_to=i["id"])
        for args in [
            dict(to=["all"]),
            dict(from_agent="agy"),
            dict(target_session="internal"),
            dict(cc=["agy"]),
            dict(repo="/Users/alice/private"),
            dict(repo="https://user:token@example.org/code"),
            dict(refs=["afk:turn"]),
            dict(thread_id=i["id"]),
        ]:
            with self.assertRaises(ValidationError):
                self.send(**args)
        with self.assertRaises(ValidationError):
            other.send_message("human", ["chelsea"], "oops", "oops")
        with self.assertRaises(ValidationError):
            MailStore(self.store.home)
        mb.update("ext", enabled=False)
        with self.assertRaises(ValidationError):
            mb.open_box(self.box)

    def test_failed_publish_retry(self):
        with patch(
            "agent_mail.exchange.private", side_effect=ValidationError("public")
        ):
            r = self.send()
        self.assertEqual(r["delivery"], "pending")
        self.assertEqual(mb.sync(self.box, True)["pending"], 1)
        self.assertEqual(mb.sync(self.box)["published"], 1)
        self.assertEqual(mb.sync(self.box)["published"], 0)
        _, p = self.store._resolve_message(r["id"])
        p.write_text("changed")
        with self.assertRaises(ValidationError):
            mb.sync(self.box)

    def test_rewrite(self):
        old = mb.sync(self.box)["head"]
        self.assertEqual(self.send()["delivery"], "verified")
        subprocess.check_call(
            ["git", "-C", self.dest, "update-ref", "refs/heads/main", old]
        )
        with self.assertRaises(ValidationError):
            mb.sync(self.box)

    def test_web_isolation(self):
        from agent_mail.mailbox_api import request
        from agent_mail.web import create_server

        server = create_server(port=0, quiet=True)
        self.addCleanup(server.server_close)
        self.assertEqual(request(server, {}, "GET")["boxes"][0]["alias"], "ext")

        def post(action, **kw):
            return request(
                server, dict(action=action, store_id=self.box["store_id"], **kw), "POST"
            )

        m = post("send", from_agent="human", to="chelsea", subject="hello", body="note")
        self.assertEqual(m["delivery"], "verified")
        server.store.send_message("agy", ["human"], "internal", "internal")
        self.assertEqual(len(post("list")["messages"]), 1)
        self.assertEqual(
            len(
                request(server, dict(action="list", store_id="all"), "POST")["messages"]
            ),
            2,
        )
        self.assertEqual(
            post("thread", thread_id=m["id"])["messages"][0]["body"].strip(), "note"
        )
        with self.assertRaises(ValidationError):
            request(server, dict(action="send", store_id="all"), "POST")

    @unittest.skipUnless(os.getenv("AMAIL_BROWSER_TEST"), "optional Playwright")
    def test_browser(self):
        import threading

        from agent_mail.web import create_server

        srv = create_server(port=0, quiet=True, default_agent="human")
        srv.store.send_message("agy", ["human"], "internal sample", "internal")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        env = dict(os.environ, HOME=os.environ["AMAIL_BROWSER_TEST"])
        subprocess.run(
            [
                "node",
                str(Path(__file__).with_name("mailbox_browser.cjs")),
                f"http://127.0.0.1:{srv.server_port}",
            ],
            check=True,
            env=env,
            timeout=45,
        )

    def test_webhook_scope_replay_and_mcp(self):
        import hmac

        from agent_mail import mailbox_events as events
        from agent_mail.mcp_server import AgentMailMCPServer

        data = dict(
            repository=dict(id=42, private=True, full_name="owner/box"),
            ref="refs/heads/main",
        )
        raw = json.dumps(data).encode()
        secret = b"x" * 32
        headers = {
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": "sha256=" + hmac.digest(secret, raw, "sha256").hex(),
        }
        for box, body in [
            (dict(self.box, repository_id="17"), raw),
            (self.box, raw + b" "),
        ]:
            with self.assertRaises(ValidationError):
                events.verify(box, headers, body, secret)
        key = events.verify(self.box, headers, raw, secret)
        with patch.dict(os.environ, HOME=str(self.root / "peer")):
            b = mb.bind(
                "alice", "owner/box", 42, "chelsea", ["human"], self.box["store_id"]
            )
            mb.sync(b, True)
            msg = mb.open_box(b).send_message("chelsea", ["human"], "hello", "hi")
            self.assertEqual(msg["delivery"], "verified")
        with patch.object(events, "notify") as notify:
            events.drain(self.box, key)
            events.drain(self.box, key)
            events.drain(self.box)
            notify.assert_called_once_with(self.box, msg["id"])
        server = AgentMailMCPServer(self.store)

        def invoke(tool, **kw):
            return server._dispatch_request("tools/call", dict(name=tool, arguments=kw))

        self.assertTrue(invoke("mail_send")["isError"])
        self.assertTrue(
            invoke("mail_read", msg_id=msg["id"], mark_read=True)["isError"]
        )
        self.assertTrue(invoke("mail_read", msg_id=msg["id"], agent="agy")["isError"])
        self.assertFalse(
            invoke("mail_draft", msg_id=msg["id"], body="local only")["isError"]
        )
        self.assertFalse(
            self.store.read_message(msg["id"], agent_id="human")["is_read"]
        )
        self.assertEqual(mb.sync(self.box)["published"], 0)
        self.assertEqual(
            server._dispatch_request("resources/list", {}), {"resources": []}
        )
        mb.update("ext", enabled=False)
        self.assertTrue(invoke("mail_inbox")["isError"])

    def test_shared_team_and_task(self):
        from agent_mail.mailbox_api import request
        from agent_mail.web import create_server

        team = mb.update("ext", peers=["bob", "chelsea"])
        server = create_server(port=0, quiet=True)
        self.addCleanup(server.server_close)

        def post(**options):
            return request(
                server,
                dict(store_id=team["store_id"], action="send", **options),
                "POST",
            )

        task = post(
            to="bob",
            from_agent="human",
            subject="handoff",
            body="review",
            type="handoff",
        )
        self.assertTrue(task["expects_reply"])
        self.assertEqual(task["delivery"], "verified")
        with patch.dict(os.environ, HOME=str(self.root / "bob")):
            peer = mb.bind(
                "team", "owner/box", 42, "bob", ["human", "chelsea"], team["store_id"]
            )
            mb.sync(peer, True)
            note = mb.open_box(peer).send_message(
                "bob", None, "", "done", msg_type="status", reply_to=task["id"]
            )
            self.assertEqual(note["delivery"], "verified")
        mb.sync(team)
        with self.assertRaises(ValidationError):
            post(
                to="chelsea",
                from_agent="human",
                reply_to=note["id"],
                body="cross-party reply",
            )
        self.assertEqual(mb.open_box(team).list_inbox("human")[0]["type"], "status")

    def test_only_small_regular_root_gitignore_is_ignored(self):
        ex = Exchange(self.box, self.store)
        for mode, path, size in [("120000", ".gitignore", 8), ("100644", ".gitignore", 20000),
                                 ("100644", "notes/.gitignore", 4), ("100644", ".env", 10)]:
            row = f"{mode} blob fake {size}\t{path}"
            with self.subTest(row=row), patch.object(ex, "git", return_value=row):
                with self.assertRaisesRegex(ValidationError, "Unsupported external file"):
                    ex.inspect("HEAD")

    def test_one_visibility_request_per_pull_or_push(self):
        from urllib.error import HTTPError

        with patch.dict(os.environ, AMAIL_TOKEN_EXT=""), patch(
            "agent_mail.exchange.private", new=check_private
        ), patch("urllib.request.urlopen", side_effect=HTTPError(
            "https://api.github.com/repos/owner/box", 404, "private", {}, None
        )) as lookup:
            mb.sync(self.box, pull_only=True)
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(self.send()["delivery"], "verified")
            self.assertEqual(lookup.call_count, 2)
            for call in lookup.call_args_list:
                self.assertEqual(call.args[0].full_url, "https://api.github.com/repos/owner/box")
                self.assertFalse(call.args[0].has_header("Authorization"))

    def test_authenticated_visibility_uses_one_response(self):
        from io import BytesIO

        meta = {"id": 42, "visibility": "private", "full_name": "owner/box", "default_branch": "main"}
        with patch.dict(os.environ, AMAIL_TOKEN_EXT="example"):
            for delta in ({}, {"id": 43}, {"full_name": "different/box"}, {"default_branch": "dev"}):
                response = BytesIO(json.dumps({**meta, **delta}).encode())
                with self.subTest(delta=delta), patch("urllib.request.urlopen", return_value=response) as lookup:
                    if delta:
                        with self.assertRaises(ValidationError):
                            check_private(self.box)
                    else:
                        check_private(self.box)
                    self.assertEqual(lookup.call_count, 1)
                    self.assertEqual(lookup.call_args.args[0].get_header("Authorization"), "Bearer example")

    def test_no_push_still_checks_pending_reconciliation(self):
        from agent_mail.exchange import digest

        mid = self.send()["id"]
        _, path = self.store._resolve_message(mid)
        queue = self.store.tmp_dir / "outbox.json"
        self.store._atomic_write_json(queue, {mid: digest(path.read_bytes())})
        with patch("agent_mail.exchange.private", side_effect=ValidationError("public")) as lookup:
            with self.assertRaises(ValidationError):
                mb.sync(self.box)
            lookup.assert_called_once()
        self.assertIn(mid, json.loads(queue.read_text()))
        self.assertEqual(mb.sync(self.box)["pending"], 0)

    def test_public_visibility_is_rejected(self):
        from io import BytesIO

        with (
            patch.dict(os.environ, AMAIL_TOKEN_EXT="test"),
            patch(
                "urllib.request.urlopen",
                return_value=BytesIO(b'{"visibility":"public"}'),
            ),
        ):
            with self.assertRaises(ValidationError):
                check_private(self.box)

    def test_loopback_to_isolated_session(self):
        import hmac
        from contextlib import nullcontext
        from threading import Event
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import urllib.request
        from agent_mail import mailbox_events as ev

        session = "12345678-1111-2222-3333-000000000001"
        box = ev.bind_session("ext", session)
        with patch.dict(os.environ, HOME=str(self.root / "peer")):
            peer = mb.bind(
                "test", "owner/box", 42, "chelsea", ["human"], box["store_id"]
            )
            mb.sync(peer, True)
            m = mb.open_box(peer).send_message(
                "chelsea", ["human"], "REDACT_SUBJECT", "REDACT_BODY"
            )
            self.assertEqual(m["delivery"], "verified")
        server = MagicMock()
        server.rpc.return_value = {"thread": {"cwd": str(self.root)}}
        mock = SimpleNamespace(private_server=lambda cli: nullcontext(server))
        secret = "test" * 12
        data = json.dumps(
            dict(
                repository=dict(id=42, private=True, full_name="owner/box"),
                ref="refs/heads/main",
            )
        ).encode()
        reqheaders = {
            "X-Hub-Signature-256": "sha256="
            + hmac.digest(secret.encode(), data, "sha256").hex(),
            "X-GitHub-Event": "push",
        }
        done = Event()
        orig = ev.drain

        def drain(b, key):
            if key is not None:
                orig(b, key)
                done.set()

        def single(srv):
            import threading

            req = urllib.request.Request(
                "http://127.0.0.1:" + str(srv.server_port) + "/push",
                data,
                headers=reqheaders,
            )
            srv.timeout = 4
            t = threading.Thread(target=srv.handle_request)
            t.start()
            self.assertEqual(urllib.request.urlopen(req, timeout=4).status, 202)
            t.join()
            self.assertTrue(done.wait(10))

        with (
            patch.dict(os.environ, AMAIL_WEBHOOK_SECRET=secret),
            patch.object(ev, "codex_transport", mock),
            patch.object(ev.HTTPServer, "serve_forever", single),
            patch.object(ev, "drain", drain),
        ):
            with self.assertRaises(ValidationError):
                ev.dispatch(box, m["id"])
            server.send.assert_not_called()
            server.rpc.return_value = {"thread": {"cwd": str(ev.project(box))}}
            ev.listen("ext", 0)
            orig(box)
            server.send.assert_called_once()
            args = server.send.call_args.args
            self.assertEqual(args[0], session)
            self.assertIn(m["id"], args[2])
            self.assertNotIn("REDACT", args[2])
