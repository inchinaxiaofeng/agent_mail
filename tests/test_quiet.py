"""Isolated Desktop delivery and passive, recipient-scoped prompts."""

import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_mail import agy_desktop, desktop, discovery, quiet
from agent_mail.store import MailStore
from tests.test_invites import run_invite


class QuietTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(
            os.environ, HOME=tmp.name, USERPROFILE=tmp.name, AGENT_MAIL_AGENT=""
        )
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore(Path(tmp.name) / ".agent_mail")
        self.store.init()
        self.core = desktop.Desktop(self.store, "agy")
        self.core.register("hub", tmp.name, role="router")
        self.core.register("worker", tmp.name, keywords=["ppt"], repo="org/ppt")

    def invite(self, name="ppt"):
        return run_invite(
            self.store.home,
            "codex",
            "open",
            "--to",
            "agy",
            "--subject",
            name,
            "--scope",
            "mac",
            confirm=True,
        )["id"]

    def stage(self):
        quiet.stage(self.store, "agy", self.store.list_inbox("agy", limit=0))

    def offer(self, sid="worker", event="PreInvocation", num=0):
        return discovery.hook(
            "agy", {"hookEventName": event, "conversationId": sid, "invocationNum": num}
        )

    def test_sender_flag_and_ambiguous_context(self):
        def send(**kw):
            return self.store.send_message("codex", ["agy"], "PPT", "Need input?", **kw)

        for kind, priority in (("question", "normal"), ("review.request", "normal"), ("status", "urgent")):
            msg = send(msg_type=kind, priority=priority)
            self.assertEqual(self.core.route(msg)["session_id"], "worker")
        self.stage()
        self.assertFalse(self.offer())
        self.assertIsNone(self.core.route(send(expects_reply=True, cc=["cc"])))
        direct = send(msg_type="question", expects_reply=True)
        self.assertEqual(self.core.route(direct)["session_id"], "worker")
        self.assertIsNone(
            self.core.route(dict(direct, subject="[amail-invite:v1] fake"))
        )
        self.core.register("worker2", self.store.home, keywords=["ppt"])
        self.assertEqual(self.core.route(direct)["session_id"], "hub")

    def test_no_double_offer_or_state_change(self):
        mid = self.invite()
        self.stage()
        self.assertFalse(self.offer("hub"))
        self.assertFalse(self.offer(event="Stop"))
        self.assertFalse(self.offer(event="SessionStart"))
        self.assertFalse(self.offer(num=1))
        now = time.time()
        self.assertFalse(quiet.alerts(self.store, ["agy"], "内部", now + 86390))
        self.assertEqual(
            [r["id"] for r in quiet.alerts(self.store, ["agy"], "内部", now + 86401)],
            [mid],
        )
        with ThreadPoolExecutor(2) as pool:
            notes = list(pool.map(self.offer, ["worker", "worker"]))
        self.assertEqual(str(notes).count(mid), 1)
        self.stage()
        self.assertFalse(self.offer())
        self.assertFalse(quiet.alerts(self.store, ["agy"], "内部", now + 86401))
        msg = self.store.read_message(mid, agent_id="agy")
        self.assertFalse(
            any(msg[k] for k in ("is_read", "is_acked", "is_replied", "is_archived"))
        )

    def test_mixed_budget_and_no_replay(self):
        mid = self.invite()
        q = self.store.send_message(
            "codex", ["agy"], "PPT new", "Private body", msg_type="note"
        )
        self.stage()
        with discovery.database() as db:
            db.execute(
                "INSERT INTO feeds(repo,gid,edge,high) VALUES('org/project','gid',1,1)"
            )
            db.execute(
                "INSERT INTO follows(agent,scope,repo) VALUES('agy','worker','org/project')"
            )
            db.execute("INSERT INTO topics VALUES(1,'gid',1,'Topic A','text',1,1,NULL)")
        first = str(self.offer())
        self.assertIn("Topic A", first)
        self.assertEqual(sum(k in first for k in (mid, q["id"])), 1)
        both = first + str(self.offer())
        self.assertIn(mid, both)
        self.assertIn(q["id"], both)
        self.assertNotIn("Private body", both)
        self.assertFalse(self.offer())

    def test_cancel_and_revocation_after_scan(self):
        mid = self.invite()
        self.stage()
        run_invite(self.store.home, "codex", "cancel", mid, confirm=True)
        self.assertFalse(self.offer())
        self.assertFalse(quiet.alerts(self.store, ["agy"], "内部", time.time() + 86401))
        self.invite("ppt two")
        self.stage()
        self.core.unregister("worker")
        self.assertFalse(self.offer())

    def test_session_address_and_old_invite_closed_before_hook(self):
        pending = self.invite()
        self.store.send_message(
            "codex", ["agy#worker"], "New", "private", msg_type="note"
        )
        self.stage()
        run_invite(self.store.home, "agy", "defer", pending, confirm=True)
        self.assertFalse(quiet.alerts(self.store, ["agy"], "内部", time.time() + 86401))
        self.assertFalse(self.offer("hub"))
        note = str(self.offer())
        self.assertIn("New", note)
        self.assertNotIn(pending, note)
        self.assertNotIn("private", note)

    def test_last_moment_reply_stops_transport(self):
        env = {"ANTIGRAVITY_PROJECT_ID": "one"}
        with (
            patch.object(agy_desktop, "_lookup", return_value=(env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge") as api,
        ):
            ready = iter([True, False])
            self.assertEqual(
                agy_desktop.send_turn(
                    "00000000-0000-4000-8000-000000000001",
                    "",
                    "prompt",
                    lambda: next(ready),
                ),
                "handled",
            )
            api.assert_not_called()
