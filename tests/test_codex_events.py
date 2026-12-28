"""Exercise the file listener without delivering to real chats."""
import importlib.util
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.test_codex_router import CONFIG, HUB, ALPHA, BRAVO

SCRIPT = Path(__file__).resolve().parents[1] / "skills/agent-mail/scripts/codex_events.py"
spec = importlib.util.spec_from_file_location("codex_events", SCRIPT)
events = importlib.util.module_from_spec(spec)
spec.loader.exec_module(events)


class EventTests(unittest.TestCase):
    def setUp(self):
        policy = patch.dict(os.environ, AGENT_MAIL_CODEX_ALLOW_REPLIES="0",
                            AGENT_MAIL_CODEX_AGY_INTERNAL="0")
        policy.start()
        self.addCleanup(policy.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        db = sqlite3.connect(self.home / "events.db")
        self.addCleanup(db.close)
        self.inbox = events.router.Inbox(self.home, db, CONFIG, self.home)
        self.store = self.inbox.store
        self.store.init()
        (self.home / "watch.local.json").write_text('{"agents":{"agy":{"enabled":true}}}')
        self.notifications = []
        context = patch.object(events, "private_server")
        self.server = context.start().return_value.__enter__.return_value
        self.addCleanup(context.stop)
        self.server.check.return_value = "previous"

    def send(self, subject="Alpha", **kwargs):
        kwargs.setdefault("msg_type", "question")
        return self.store.send_message("fixture", "codex", subject, "external data", **kwargs)["id"]

    def drain(self):
        return events.drain(self.inbox, "mock", self.notifications.append)

    @unittest.skipUnless(hasattr(select, "kqueue"), "macOS file events")
    def test_file_arrival_and_idle(self):
        with events.changes(self.store.messages_dir) as wait:
            self.assertFalse(wait(.05))
            mid = self.send()
            self.assertTrue(wait(1))
            self.drain()
            self.assertFalse(wait(.05))
            self.server.send.assert_called_once_with(ALPHA, "previous", events.NOTICE.format(mid=mid))
            self.assertEqual(self.store.list_inbox("codex", unread_only=True)[0]["id"], mid)

    def test_direct_reply_permission_is_local_and_opt_in(self):
        mid = self.send(expects_reply=True)
        self.drain()
        self.server.send.assert_called_once_with(ALPHA, "previous", events.NOTICE.format(mid=mid))
        self.server.send.reset_mock()
        os.environ["AGENT_MAIL_CODEX_ALLOW_REPLIES"] = "1"
        mid = self.send("untrusted subject", target_session=HUB)
        self.drain()
        self.drain()
        self.server.send.assert_called_once_with(HUB, "previous", events.TRIAGE_NOTICE.format(mid=mid))
        msg = self.store.read_message(mid, agent_id="codex")
        self.assertFalse(msg["is_read"] or msg["is_acked"] or msg["is_archived"])
        self.assertEqual(self.store.get_thread(mid)["count"], 1)

    def test_reply_permission_excludes_indirect_or_conflicting_targets(self):
        os.environ["AGENT_MAIL_CODEX_ALLOW_REPLIES"] = "1"
        for msg in (dict(to=["all"]), dict(to=["agy"], cc=["codex"]),
                    dict(to=["codex"], target_session=BRAVO),
                    dict(to=["codex#" + ALPHA], cc=["codex#" + BRAVO])):
            self.assertEqual(events.notification({"from": "agy", **msg}, ALPHA), events.NOTICE)
        self.assertEqual(events.notification({"from": "agy", "to": ["codex#" + ALPHA]}, ALPHA),
                         events.REPLY_NOTICE)

    def test_internal_discussion_is_limited_to_direct_agy_mail(self):
        os.environ["AGENT_MAIL_CODEX_AGY_INTERNAL"] = "1"
        msg = {"from": "agy", "to": ["codex#" + ALPHA]}
        self.assertEqual(events.notification(msg, ALPHA), events.NOTICE)
        os.environ["AGENT_MAIL_CODEX_ALLOW_REPLIES"] = "1"
        self.assertEqual(events.notification(msg, BRAVO), events.NOTICE)
        self.assertEqual(events.notification(dict(msg, to=["all"], cc=["codex"]), HUB), events.NOTICE)
        for sender in ("human", "cc", "agy-other"):
            self.assertEqual(events.notification({**msg, "from": sender}, ALPHA), events.REPLY_NOTICE)
        mid = self.store.send_message("agy", "codex#" + ALPHA, "untrusted title",
                                      "untrusted body", msg_type="review.request")["id"]
        self.drain()
        self.drain()
        notice = events.AGY_NOTICE.format(mid=mid)
        self.server.send.assert_called_once_with(ALPHA, "previous", notice)
        self.assertNotIn("untrusted", notice)
        for rule in ("内部讨论", "先回复可答部分", "reply_to", "不自动 ACK", "禁止抄送"):
            self.assertIn(rule, notice)
        self.assertNotIn("涉及敏感信息、额外授权", notice)
        self.assertEqual(self.store.get_thread(mid)["count"], 1)
        self.assertTrue(self.store.list_inbox("codex", unread_only=True)[0]["needs_reply"])

    def test_reply_permission_requires_one_sender(self):
        os.environ["AGENT_MAIL_CODEX_ALLOW_REPLIES"] = "1"
        for sender in ("all", "@plan:alpha", "agy,cc", "codex", "agent-mail-watch", ""):
            msg = {"from": sender, "to": ["codex"]}
            self.assertEqual(events.notification(msg, ALPHA), events.NOTICE)

    def test_mcp_answer_returns_to_origin_only_once(self):
        from agent_mail.mcp_server import AgentMailMCPServer
        from agent_mail.desktop import Desktop

        core = self.inbox.core
        sid = "00000000-0000-4000-8000-000000000099"
        core.register(sid, self.home, replies_only=True)
        server = AgentMailMCPServer(self.store, "codex")
        params = {"name": "mail_send", "_meta": {"threadId": sid}, "arguments": {
            "to": ["agy"], "msg_type": "question", "body": "How much?", "subject": "Alpha",
            "expects_reply": True,
        }}
        with (patch.dict(os.environ, CODEX_THREAD_ID=BRAVO),
              patch("agent_mail.desktop.verify_codex", return_value=True) as check):
            result = server._dispatch_request("tools/call", params)
            check.assert_called_once_with(sid, str(self.home.resolve()))
        import json
        q = json.loads(result["content"][0]["text"])["id"]
        self.assertNotIn(sid, str(result))
        def reply(body, sender="agy", **kw):
            return self.store.send_message(sender, ["codex"], "", body, reply_to=q, **kw)
        self.assertIsNone(core.route(reply("谢谢，已收到！")))
        self.assertIsNone(core.route(reply("Other", "human")))
        self.assertIsNone(core.route(reply("Other", target_session=BRAVO)))
        self.assertIsNone(core.route(reply("Other", cc=["cc"])))
        first = reply("6", msg_type="status")
        reply("second")
        self.server.check.side_effect = [events.Busy(), "previous"]
        self.assertEqual(self.drain(), 60)
        self.server.send.assert_not_called()
        self.drain()
        self.drain()
        self.server.send.assert_called_once()
        args = self.server.send.call_args.args
        self.assertEqual(args[0], sid)
        self.assertIn(first["id"], args[2])
        self.assertIn(f'amail check {first["id"]} --as codex --brief', args[2])
        self.assertIn("不回信", args[2])
        self.assertNotIn("How much?", args[2])
        self.assertEqual(core.delivery(first["id"])["state"], "delivered")
        self.assertFalse(self.store.read_message(first["id"], agent_id="codex")["is_read"])
        self.assertEqual(Desktop(self.store, "codex").owner(first), sid)

    def test_mcp_never_guesses_origin_or_wakes_on_old_notes(self):
        from agent_mail.mcp_server import AgentMailMCPServer
        import json

        core = self.inbox.core
        core.register(ALPHA, self.home)
        server = AgentMailMCPServer(self.store, "codex")
        args = {"name": "mail_send", "arguments": {
            "to": ["agy"], "msg_type": "question", "body": "Q", "subject": "Alpha",
            "threadId": ALPHA,
        }}
        for meta in ({}, {"threadId": BRAVO}, {"threadId": ALPHA}):
            with (patch.dict(os.environ, CODEX_THREAD_ID=ALPHA),
                  patch("agent_mail.desktop.verify_codex", return_value=False)):
                r = server._dispatch_request("tools/call", dict(args, _meta=meta))
            q = json.loads(r["content"][0]["text"])["id"]
            n = self.store.send_message("agy", ["codex"], "", "Result", reply_to=q)
            self.assertFalse(core.owner(n))
            self.assertIsNone(core.route(n))
        self.drain()
        self.server.send.assert_not_called()

    def test_question_answer_rechecks_binding_and_read_state(self):
        from agent_mail.desktop import after_send

        core = self.inbox.core
        core.register(ALPHA, self.home)
        for cancel in ("read", "unbind", "move"):
            q = self.store.send_message("codex", ["agy"], "Alpha", "Q?", msg_type="question")
            with (patch.dict(os.environ, CODEX_THREAD_ID=ALPHA),
                  patch("agent_mail.desktop.verify_codex", return_value=True)):
                after_send(self.store, q)
            n = self.store.send_message("agy", ["codex"], "", "Result", reply_to=q["id"])
            choice = core.route(n)
            self.assertTrue(core.reserve(n, choice))
            if cancel == "read":
                self.store.read_message(n["id"], agent_id="codex", mark_read=True)
            elif cancel == "move":
                core.bind(q["id"], BRAVO, "agy")
            else:
                core.unbind(q["id"])
            self.assertFalse(core.ready(n["id"], ALPHA))
            core.finish(n["id"], "handled")

    def test_batches_and_owner(self):
        root = self.send()
        self.send("unknown", reply_to=root)
        for _ in range(9):
            self.send("unknown")
        self.drain()
        self.drain()
        targets = [call.args[0] for call in self.server.send.call_args_list]
        self.assertEqual(targets.count(ALPHA), 2)
        self.assertEqual(targets.count(HUB), 9)

    def test_busy_then_idle(self):
        self.send()
        self.server.check.side_effect = [events.Busy(), "previous"]
        self.assertEqual(self.drain(), 60)
        self.server.send.assert_not_called()
        self.assertIsNone(self.drain())
        self.server.send.assert_called_once()

    def test_busy_backlog_does_not_block_another_session(self):
        backlog = [self.send() for _ in range(12)]
        ready = self.send("Bravo")

        def check(sid, project):
            if sid == ALPHA:
                raise events.Busy()
            return "previous"

        self.server.check.side_effect = check
        self.assertEqual(self.drain(), 60)
        self.server.send.assert_called_once_with(BRAVO, "previous", events.NOTICE.format(mid=ready))
        self.assertEqual(self.server.check.call_count, 2)
        self.assertEqual({mid for mid, in self.inbox.db.execute("SELECT id FROM busy")}, set(backlog))
        self.server.check.side_effect = None
        self.assertIsNone(self.drain())
        sent = [call.args[2] for call in self.server.send.call_args_list]
        self.assertCountEqual(sent, [events.NOTICE.format(mid=m) for m in [ready, *backlog]])
        self.assertEqual(self.inbox.db.execute("SELECT count(*) FROM busy").fetchone()[0], 0)
        self.assertEqual(self.notifications, [])

    def test_busy_thread_cannot_be_overtaken_by_a_redirect(self):
        root = self.send()
        reply = self.send("Bravo", reply_to=root, target_session=BRAVO)
        other = self.send("Bravo")
        self.server.check.side_effect = [events.Busy(), "previous"]
        self.assertEqual(self.drain(), 60)
        self.server.send.assert_called_once_with(BRAVO, "previous", events.NOTICE.format(mid=other))
        self.server.check.side_effect = None
        self.assertIsNone(self.drain())
        self.assertEqual([(c.args[0], c.args[2]) for c in self.server.send.call_args_list[1:]],
                         [(ALPHA, events.NOTICE.format(mid=root)), (HUB, events.TRIAGE_NOTICE.format(mid=reply))])

    def test_busy_bounded(self):
        backlog = [self.send() for _ in range(12)]
        self.server.check.side_effect = events.Busy()
        self.drain()
        with self.inbox.db as db:
            db.execute("UPDATE busy SET since=0")
        self.assertIsNone(self.drain())
        self.assertIsNone(self.drain())
        self.assertCountEqual(self.notifications, backlog)
        self.server.send.assert_not_called()

    def test_uncertain_no_resend(self):
        mid = self.send()
        self.server.send.side_effect = TimeoutError()
        with self.assertLogs(level="ERROR"):
            self.drain()
        self.drain()
        self.assertEqual(self.notifications, [mid])
        self.server.send.assert_called_once()

    def test_warning_requires_matching_turn(self):
        s = object.__new__(events.Server)
        s.cli, s.url = "mock", "unix:///test"
        result = subprocess.CompletedProcess([], 0, "", "already has an active writer")
        row = dict(id="new", status="completed", completedAt=1,
                   items=[dict(type="userMessage", content=[dict(text="expected")])])
        with patch.object(events.subprocess, "run", return_value=result), \
                patch.object(events.time, "sleep"), patch.object(s, "last", return_value=row), \
                self.assertLogs(level="WARNING"):
            s.send(HUB, "previous", "expected")
            with self.assertRaises(RuntimeError):
                s.send(HUB, "previous", "different")

    def test_incomplete_turn_is_busy(self):
        server = object.__new__(events.Server)
        server.rpc = lambda *args, **kwargs: {"thread": {
            "id": HUB, "cwd": "/test/Inbox", "status": {"type": "notLoaded"}}}
        server.last = lambda sid: {"status": "interrupted", "completedAt": None}
        with self.assertRaises(events.Busy):
            server.check(HUB, "Inbox")

    def test_inflight_crash_requires_review(self):
        mid = self.send()
        self.inbox.scan(now=100)
        with self.assertLogs(level="ERROR"):
            self.drain()
        self.assertEqual(self.notifications, [mid])
        self.server.send.assert_not_called()

    @unittest.skipUnless(hasattr(select, "kqueue"), "macOS file events")
    def test_registry_signal_and_no_ledger_feedback(self):
        core = self.inbox.core
        with events.changes(self.store.messages_dir, core.signal) as wait:
            self.assertFalse(wait(.03))
            core.notify()
            self.assertTrue(wait(1))
            self.drain()
            self.assertFalse(wait(.05))

    def test_router_to_worker_no_duplicate_or_reply_by_hub(self):
        os.environ["AGENT_MAIL_CODEX_ALLOW_REPLIES"] = "1"
        mid = self.send("unknown", target_session=HUB)
        self.drain()
        self.inbox.core.delegate(mid, ALPHA, HUB)
        self.drain()
        self.drain()
        self.assertEqual([(c.args[0], c.args[2]) for c in self.server.send.call_args_list], [
            (HUB, events.TRIAGE_NOTICE.format(mid=mid)),
            (ALPHA, (events.REPLY_NOTICE + events.DELEGATED).format(mid=mid))])
        self.assertEqual(self.store.get_thread(mid)["count"], 1)

    def test_answer_while_busy_cancels_wake(self):
        mid = self.send()
        self.server.check.side_effect = events.Busy()
        self.assertEqual(self.drain(), 60)
        self.store.send_message("codex", "fixture", "ok", "reply", reply_to=mid)
        self.assertIsNone(self.drain())
        self.server.send.assert_not_called()
        self.assertEqual(self.inbox.core.delivery(mid)["state"], "handled")
        self.assertIsNone(self.inbox.db.execute("SELECT id FROM busy").fetchone())

    def test_preflight_timeout_retries_only_before_enqueue(self):
        mid = self.send()
        self.server.check.side_effect = [TimeoutError(), "previous"]
        self.assertEqual(self.drain(), 60)
        self.assertEqual(self.inbox.core.delivery(mid)["state"], "busy")
        self.assertIsNone(self.drain())
        self.server.send.assert_called_once()
        self.assertEqual(self.inbox.core.delivery(mid)["state"], "delivered")
