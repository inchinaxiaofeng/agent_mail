"""Real signed mail and Git fixtures, Desktop transport stubbed."""

import io
import json
import os
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest.mock import patch

from agent_mail import cli, team_client, team_live, waiting
from agent_mail import cooperation as co
from agent_mail import mailboxes as mb
from agent_mail import team_delivery as td
from agent_mail import team_desktop as bridge
from agent_mail.store import ValidationError
from tests import test_team_desktop as base
from tests.test_team_live import _profile

ME, PEER = base.ME, base.PEER


class Conversation(unittest.TestCase):
    def setUp(self):
        self.fix = base.TeamDesktop()
        self.addCleanup(self.fix.doCleanups)
        self.fix.setUp()
        self.live = self.fix.live
        self.store = self.live.store
        self.policy = td._workspace(self.live.box, ME) / "ROUTER_INFO.md"
        self.policy.write_text(bridge.DIRECT_REPLIES + "\n")
        self.q = self.fix.question()

    def config(self, mode="auto", sid="origin", v=None):
        return co.configure(self.store, ME, self.q, mode, sid, "Agree on criteria", v or 0, web=True)

    def show(self):
        return co.describe(self.store, ME, self.q)

    def answer(self, parent, body="I suggest checking two events"):
        return self.live.ask(body, parent=parent, kind="note", expects=False)

    def act(self, mid, op="ask", text="Which criteria?", version=None):
        return co.act(self.store, ME, mid, op, version or self.show()["version"], text)

    def test_real_signed_exchange(self):
        self.assertEqual(self.config()["session"], "origin")
        first = self.answer(self.q)
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.live.drain(), [])
        self.assertIn("coop", self.fix.calls[0][1])
        self.assertNotIn("I suggest", self.fix.calls[0][1])
        r = self.act(first)
        self.assertEqual(r["delivery"], "verified")
        self.assertEqual(waiting.status(self.store, ME, self.q)["state"], "notified")
        self.assertEqual(waiting.status(self.store, ME, r["id"])["state"], "waiting")
        self.assertEqual(r["reply_to"], first)
        self.assertEqual(r["to"], [PEER])
        with self.assertRaises(ValidationError):
            self.act(first)
        self.answer(r["id"], "More than one device")
        second = self.answer(r["id"], "Add a simultaneous refresh")
        self.assertEqual(self.live.drain(), ["quiet", "completed"])
        self.assertEqual(self.live.drain(), [])
        self.assertEqual(self.act(second, "done", "Agreed")["status"], "done")
        self.answer(r["id"], "Thanks for confirming")
        self.assertEqual(self.live.drain(), ["quiet"])
        self.assertEqual([x[0] for x in self.fix.calls], ["origin", "origin"])
        self.assertTrue(self.show()["verified"])

    def test_takeover(self):
        self.config()
        first = self.answer(self.q)
        self.live.drain()
        v = self.show()["version"]
        self.config("take", v=v)
        with self.assertRaises(ValidationError):
            self.act(first, version=v)
        with self.assertRaises(ValidationError):
            bridge.reply_once(self.store, ME, first, "stale")
        with self.assertRaises(ValidationError):
            self.config("auto", v=v)
        self.answer(self.q, "Another question")
        self.assertEqual(self.live.drain(), ["quiet"])

    def test_brief_does_not_expand_registration(self):
        self.config("brief")
        first = self.answer(self.q)
        self.live.drain()
        self.assertIn("只读", self.fix.calls[-1][1])
        with self.assertRaises(ValidationError):
            self.act(first)
        other = self.live.ask("Unrelated")
        with self.assertRaises(ValidationError):
            co.configure(self.store, ME, other, "auto", "origin", "test", 0, web=True)
        self.assertEqual(self.live.drain(), ["triaged"])
        self.assertEqual(self.fix.calls[-1][0], "hub")

    def test_decision_switch_and_revoke(self):
        self.config()
        first = self.answer(self.q)
        self.live.drain()
        self.act(first, "decide", "Need a decision")
        self.assertEqual(self.show()["status"], "decide")
        self.answer(self.q, "New constraint")
        self.assertEqual(self.live.drain(), ["waiting"])
        self.config("auto", "project", self.show()["version"])
        self.assertEqual(self.live.drain(), ["handled"])
        self.assertEqual(len(self.fix.calls), 1)
        self.answer(self.q, "Fresh request")
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.fix.calls[-1][0], "project")
        self.policy.write_text("Disabled")
        with patch.dict(os.environ, CODEX_THREAD_ID="project"), self.assertRaises(ValidationError):
            self.act(self.show()["current"])

    def test_no_loop_and_pending(self):
        self.config()
        self.answer(self.q, "收到")
        first = self.answer(self.q)
        self.assertEqual(self.live.drain(), ["quiet", "completed"])
        r = self.act(first)
        second = self.answer(r["id"])
        self.live.drain()
        self.assertEqual(self.act(second)["status"], "decide")
        self.assertEqual(self.show()["turns"], 1)

    def test_once(self):
        self.config("once")
        mid = self.answer(self.q)
        self.live.drain()
        with self.assertRaises(ValidationError):
            self.act(mid)
        self.assertEqual(self.act(mid, "answer")["delivery"], "verified")
        self.assertEqual(self.show()["status"], "done")

    def test_web_handoff_reject_stale_and_manual_send(self):
        def web(mode, mid=None, **extra):
            return self.live.web("coop", identity=PEER, receiver=ME, id=mid or self.q, mode=mode, **extra)

        with self.assertRaises(ValidationError):
            self.live.web("coop", identity=ME, receiver=ME, id=self.q, mode="show")
        v = web("show")["version"]
        with self.assertRaises(ValidationError):
            web("auto", session="project", version=v, goal="test")
        web("auto", session="origin", version=v, goal="test", confirm=True)
        mid = self.answer(self.q)
        self.live.drain()
        current = web("show")
        self.assertEqual(current["current"], mid)
        web("once", mid, session="project", version=current["version"], confirm=True, include=True)
        with self.assertRaises(ValidationError):
            self.act(mid, version=current["version"])
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.fix.calls[-1][0], "project")
        web("take", version=web("show")["version"], confirm=True)
        res = self.live.web("send", identity=ME, from_agent=ME, reply_to=mid, to=PEER, body="Manual reply")
        self.assertEqual(res["delivery"], "verified")
        self.assertEqual(self.live.drain(), [])

    def test_cli_three_stalls_pause(self):
        def run(op, mid, *args):
            out = io.StringIO()
            with redirect_stdout(out), patch("sys.stdin", io.StringIO("No new data")):
                code = cli.main(["--mailbox", "work", "coop", op, mid, "--as", ME, *args])
            self.assertEqual(code, 0)
            return json.loads(out.getvalue())

        self.fix.core.register("origin", self.live.root)
        self.assertEqual(run("auto", self.q, "--goal", "Agree on criteria")["mode"], "auto")
        for n in range(3):
            mid = self.answer(self.q, f"More info {n}")
            self.assertEqual(self.live.drain(), ["completed"])
            v = run("show", mid)["version"]
            result = run("stall", mid, "--version", str(v), "--body-file", "-")
            self.assertEqual(result["status"], "paused" if n == 2 else "waiting")
        self.answer(self.q, "Unrelated followup")
        self.assertEqual(self.live.drain(), ["waiting"])
        self.assertEqual(len(self.fix.calls), 3)
        self.assertIsNone(self.show()["out"])

    def test_new_supplement_cancels_old_turn(self):
        self.config()
        first = self.answer(self.q)
        self.live.drain()
        second = self.answer(self.q, "New criterion")
        with self.assertRaises(ValidationError):
            self.act(first)
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.act(second, "answer", "收到。")["status"], "decide")
        self.assertIsNone(self.show()["out"])

    def test_no_claiming_existing_question_or_other_session(self):
        with patch.dict(os.environ, CODEX_THREAD_ID="project"), self.assertRaises(ValidationError):
            co.configure(self.store, ME, self.q, "auto", "project", "change")
        self.config("brief")
        with self.assertRaises(ValidationError):
            co.configure(self.store, ME, self.q, "auto", "origin", "change", self.show()["version"])

    def test_busy_retry_cancel(self):
        self.config()
        self.answer(self.q)
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.assertEqual(self.live.drain(), ["waiting"])
        self.assertEqual(waiting.status(self.store, ME, self.q, cancel=True)["state"], "cancelled")
        self.assertEqual(self.live.drain(), [])
        self.assertEqual(self.show()["status"], "cancelled")
        self.assertEqual(self.fix.calls, [])

    def assert_silent_resync(self, count):
        # A repeated fetch must skip dispatch entirely, including a model-only
        # classification that would leave no visible mail or Desktop reply.
        before = self.show()
        with (
            patch.object(bridge, "dispatch", wraps=bridge.dispatch) as desktop_call,
            patch.object(td, "_dispatch", wraps=td._dispatch) as adapter_call,
            patch.object(team_live, "_model") as model_call,
            patch.object(team_live, "_model_agy") as agy_call,
            patch.object(team_live, "_model_claude") as claude_call,
        ):
            for _ in range(count):
                result = mb.sync(self.live.box, pull_only=True)
                self.assertEqual((result["received"], result["published"]), (0, 0))
                self.assertEqual(self.live.drain(), [])
            for call in (desktop_call, adapter_call, model_call, agy_call, claude_call):
                call.assert_not_called()
        self.assertEqual(self.show(), before)

    def test_three_rounds_two_signed_accounts_with_extra_syncs(self):
        other = "codex@bob"

        @contextmanager
        def bob():
            with (
                patch.dict(os.environ, _profile(self.live.root / "two")),
                patch.object(team_client, "github_user", return_value="bob"),
            ):
                yield

        with bob():
            team_client.mount(
                "work",
                "owner/repo",
                1,
                "bob",
                self.live.box["store_id"],
                agents=[{"name": "codex"}],
                local=["codex"],
            )
            other_store = mb.open_box(mb.get("work"))
        mb.sync(self.live.box, pull_only=True)
        self.live.box = mb.get("work")
        self.store = mb.open_box(self.live.box)
        self.store.on_saved = bridge.remember
        q = self.store.send_message(
            ME, [other], "Sample", "choose a criterion", msg_type="question", expects_reply=True
        )
        del self.store.on_saved
        self.assertEqual(q["delivery"], "verified")
        self.q = q["id"]
        self.config()
        parent = self.q
        for i, sample in enumerate(["repeated sync", "one wake", "agreed"]):
            with bob():
                mb.sync(other_store.mailbox, pull_only=True)
                incoming = td.VerifiedInbox(other_store, other)
                self.assertTrue(incoming.unchanged(parent))
                ans = other_store.send_message(other, [ME], "", sample, reply_to=parent, msg_type="note")
                self.assertEqual(ans["delivery"], "verified")
            mb.sync(self.live.box, pull_only=True)
            self.assertEqual(self.live.drain(), ["completed"])
            self.assertEqual(len(self.fix.calls), i + 1)
            self.assert_silent_resync(3)
            if i < 2:
                out = self.act(ans["id"], "ask", ["Acceptance?", "Confirm one wake?"][i])
                self.assertEqual(out["delivery"], "verified")
                parent = out["id"]
            else:
                self.assertEqual(self.act(ans["id"], "done", "Criteria agreed")["status"], "done")
            # Exercise both waiting for the next round and the closed thread.
            self.assert_silent_resync(1)
        self.assertEqual(len(self.fix.calls), 3)
        self.assertEqual(self.show()["turns"], 2)
        self.assertEqual(self.live.drain(), [])

    def test_no_self_upgrade_after_incoming_or_from_reply_only(self):
        for mode in ("auto", "once"):
            with self.assertRaises(ValidationError):
                co.configure(self.store, ME, self.q, mode, goal="new")
        self.fix.core.register("origin", self.live.root)
        self.answer(self.q)
        for mode in ("auto", "once"):
            with self.assertRaises(ValidationError):
                co.configure(self.store, ME, self.q, mode, goal="new")
        self.assertEqual(self.show()["version"], 0)

    def test_peer_root_is_history_unless_included(self):
        mid = self.live.ask("Can we discuss?")
        co.configure(self.store, ME, mid, "once", "project", "", 0, web=True)
        self.assertEqual(self.live.drain(), ["handled"])
        self.assertEqual(self.fix.calls, [])
        new = self.live.ask("A different question")
        co.configure(self.store, ME, new, "once", "project", "", 0, web=True, include=True)
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.act_as_project(new)["delivery"], "verified")

    def act_as_project(self, mid):
        with patch.dict(os.environ, CODEX_THREAD_ID="project"):
            return co.act(
                self.store, ME, mid, "answer", co.describe(self.store, ME, mid)["version"], "New answer"
            )

    def test_observer_cannot_authorize(self):
        with patch.dict(self.store.mailbox, observe=True), self.assertRaises(ValidationError):
            self.config()

    def test_review_after_takeover(self):
        from agent_mail import web_reviews
        from tests.test_review_actions import reply

        mid = self.live.ask("Review me")
        self.assertEqual(self.live.drain(), ["triaged"])
        co.configure(self.store, ME, mid, "take", version=0, web=True)
        (row,) = web_reviews.reviews(self.store)
        result = self.live.web(**reply(row))
        self.assertEqual(result["receipt"], "verified")
        self.assertEqual(self.live.drain(), [])

    def test_thread_busy_only_retries_when_needed(self):
        self.config()
        mid = self.answer(self.q)
        view = td.VerifiedInbox(self.store, ME)
        msg = view.read_message(mid, agent_id=ME, mark_read=False)
        scope = td._scope(self.live.box, ME)
        with td._database() as db:
            self.assertEqual(
                co.choose(db, self.live.box, scope, view, msg, (None, None, "thread-busy"))[2],
                "cooperation-busy",
            )
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.live.drain(), [])
