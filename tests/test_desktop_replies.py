"""Signed local mailboxes. Stub only the Desktop decision and transport."""
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_mail import cli, team_desktop as bridge, team_delivery as td, web_reviews
from agent_mail.store import ValidationError
from tests import test_team_desktop as desk, test_review_router as review


def enable(box):
    path = td._workspace(box, desk.ME) / "ROUTER_INFO.md"
    path.write_text(bridge.DIRECT_REPLIES + "\n", encoding="utf-8")
    return path


def reply(mid):
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["--mailbox", "work", "reply", mid, "--from", desk.ME, "--once", "--body", "Answer"])
    assert rc == 0, rc
    return json.loads(out.getvalue())


class Direct(unittest.TestCase):
    def setUp(self):
        self.fixture = desk.TeamDesktop()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.live = self.fixture.live

    def test_opt_in_single_recipient_and_revocation(self):
        mid = self.live.ask("Private data should never reach the notification")
        with self.assertRaises(ValidationError):
            bridge.reply_once(self.live.store, desk.ME, mid, "No")
        path = enable(self.live.box)
        self.assertEqual(self.live.drain(), ["triaged"])
        prompt = self.fixture.calls[-1][1]
        self.assertIn("--once", prompt)
        self.assertIn("本机隐私", prompt)
        self.assertNotIn("Private data", prompt)
        self.assertNotIn("不发信", prompt)
        receipt = reply(mid)
        self.assertEqual(receipt["delivery"], "verified")
        self.assertEqual(receipt["reply_to"], mid)
        with self.assertRaises(ValidationError):
            bridge.reply_once(self.live.store, desk.ME, mid, "Duplicate")
        view = td.VerifiedInbox(self.live.store, desk.ME)
        sent = view.messages[receipt["id"]][0]
        self.assertEqual((sent.to, sent.cc, sent.thread_id, sent.type, sent.expects_reply),
                         ([desk.PEER], [], mid, "note", False))
        self.assertFalse(view.read_message(mid, agent_id=desk.ME)["is_read"])
        second = self.live.ask("New question")
        path.write_text("No permission")
        with self.assertRaises(ValidationError):
            bridge.reply_once(self.live.store, desk.ME, second, "Revoked")

    def test_pending_reply_not_duplicated(self):
        enable(self.live.box)
        mid = self.live.ask("Question")
        with patch("agent_mail.publish.finish", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            bridge.reply_once(self.live.store, desk.ME, mid, "First")
        with self.assertRaises(ValidationError):
            bridge.reply_once(self.live.store, desk.ME, mid, "Second")

    def test_no_answer_loop(self):
        enable(self.live.box)
        q = self.fixture.question()
        self.live.ask("Answer", parent=q, kind="note", expects=False)
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertNotIn("--once", self.fixture.calls[0][1])


class Owner(review.Route, unittest.TestCase):
    def setUp(self):
        review.Team.setUp(self)
        enable(self.live.box)

    post = review.Team.post

    def test_model_text_is_not_a_send_receipt(self):
        self.plan = "已发送"
        row = self.run_order(dict(self.order(), instruction="只拟稿"))
        self.assertFalse(row["reply"])
        self.assertIn("未核实到发信记录", self.preview(row)["events"][-1]["note"])
        self.assertIn("不能外发", self.prompts[0])
        self.assertNotIn("--once", self.prompts[0])

    def test_owner_reply_verified(self):
        def respond(*args, **kwargs):
            self.plan = "Answer"
            status = self.dispatch(*args, **kwargs)
            self.assertIn("--once", self.prompts[0])
            reply(self.mid)
            return status

        self.router.side_effect = respond
        self.post(dict(self.order(), instruction="回复呀"))
        for _ in range(200):
            active, history = web_reviews.lists(self.store)
            if history or active and active[0]["state"] != "assigning":
                break
            time.sleep(.03)
        self.assertFalse(active)
        row, = history
        self.assertEqual((row["state"], row["receipt"]), ("handled", "verified"))
        self.assertIn("已发送并核验", self.preview(row)["events"][-1]["note"])
