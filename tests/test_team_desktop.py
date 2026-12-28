"""Signed team mail, real local Git exchange. Only the Desktop transport is mocked."""

import io
import json
import os
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_mail import cli, desktop, team_client, web_reviews
from agent_mail import mailboxes as mb
from agent_mail import team_delivery as td
from agent_mail import team_desktop as bridge
from agent_mail.store import MailStore, ValidationError
from tests import test_team_live as fixtures

ME, PEER = fixtures.ME, fixtures.PEER


class TeamDesktop(unittest.TestCase):
    def setUp(self):
        live = fixtures.Live()
        live.setUp()
        self.addCleanup(live.doCleanups)
        self.live = live
        internal = MailStore()
        internal.init()
        self.core = desktop.Desktop(internal, "codex")
        self.core.register("hub", live.root, role="router")
        self.core.register("origin", live.root, replies_only=True)
        self.core.register("project", live.root)
        self.enable()
        for p in (
            patch.dict(os.environ, CODEX_THREAD_ID="origin"),
            patch.object(desktop, "verify_codex", return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

        def send(sid, project, text, ready):
            self.assertTrue(ready())
            self.calls.append((sid, text))
            return "completed"

        stub = patch.object(td, "_codex_turn", side_effect=send)
        stub.start()
        self.addCleanup(stub.stop)

    def enable(self, sid=None):
        bridge.configure(mb.get("work"), ME, sid)
        self.live.box = mb.get("work")
        self.live.store = mb.open_box(self.live.box)

    def question(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(
                [
                    "--mailbox",
                    "work",
                    "send",
                    "--from",
                    ME,
                    "--to",
                    PEER,
                    "--type",
                    "question",
                    "--expects-reply",
                    "--subject",
                    "Q",
                    "--body",
                    "2+3?",
                    "--confirm",
                ]
            )
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())["id"]

    def test_direct_notice_only_once(self):
        q = self.question()
        self.assertNotIn(
            "origin", td.VerifiedInbox(self.live.store).messages[q][1].read_text()
        )
        for body in ("收到", "NEVER_INLINE", "duplicate"):
            self.live.ask(body, kind="note", expects=False, parent=q)
        self.assertEqual(self.live.drain(), ["quiet", "completed", "handled"])
        self.assertEqual(self.live.drain(), [])
        self.assertEqual([sid for sid, _ in self.calls], ["origin"])
        self.assertNotIn("NEVER_INLINE", self.calls[0][1])
        self.assertIn(f"--as {ME} --brief", self.calls[0][1])
        self.assertIn("不发信", self.calls[0][1])
        self.assertNotIn("ROUTER_INFO", self.calls[0][1])

    def test_router_rules_and_delegate(self):
        mid = self.live.ask("Do not inject")
        self.assertEqual(self.live.drain(), ["triaged"])
        self.assertEqual(self.calls[0][0], "hub")
        self.assertIn("ROUTER_INFO.md", self.calls[0][1])
        self.assertNotIn("--brief", self.calls[0][1])
        self.assertNotIn("Do not inject", self.calls[0][1])
        self.assertEqual(web_reviews.reviews(self.live.store)[0]["id"], mid)
        with self.assertRaises(ValidationError):
            bridge.delegate(self.live.box, ME, mid, "project")
        with patch.dict(os.environ, CODEX_THREAD_ID="hub"):
            with self.assertRaises(ValidationError):
                bridge.delegate(self.live.box, ME, mid, "origin")
            bridge.delegate(self.live.box, ME, mid, "project")
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.calls[-1][0], "project")
        self.assertNotIn("--brief", self.calls[-1][1])
        self.assertEqual(self.live.drain(), [])

    def test_router_and_cli_are_separate_without_implicit_fallback(self):
        self.live.ask("Before Desktop registration?")
        self.enable()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["team", "clients", "work"]), 0)
        rows = json.loads(out.getvalue())["clients"]
        self.assertEqual({r["client"] for r in rows}, {"desktop", "cli"})
        self.assertNotIn("hub", out.getvalue())
        self.live.ask("New Desktop question?")
        with patch("agent_mail.team_live._model") as model:
            self.live.drain()
            model.assert_not_called()
        self.assertEqual([sid for sid, _ in self.calls], ["hub"])

    def test_override_and_fyi(self):
        self.enable("project")
        self.live.ask("FYI", kind="note", expects=False)
        self.live.ask("Question")
        self.assertEqual(self.live.drain(), ["quiet", "triaged"])
        self.assertEqual([sid for sid, _ in self.calls], ["project"])

    def test_broadcast_is_optional_even_without_a_reply_request(self):
        mids = [self.live.ask(text, to=target, kind=kind, expects=expects)
                for text, target, kind, expects in (
                    ("PRIVATE_TEXT", "all@all", "note", False),
                    ("收到", "agents@all", "status", False),
                    ("Confirm?", "all@alice", "question", True),
                )]
        self.live.ask("human only", to="human@all")
        self.live.ask("self", author=ME, to="all@all")
        self.assertEqual(self.live.drain(), ["completed"] * len(mids))
        self.assertEqual(self.live.drain(), [])
        self.assertEqual(len(self.calls), len(mids))
        for mid, (sid, prompt) in zip(mids, self.calls):
            self.assertEqual(sid, "hub")
            self.assertIn(mid, prompt)
            self.assertIn("可不回复", prompt)
            self.assertIn("原发件人", prompt)
            self.assertIn("无需另行授权", prompt)
            self.assertIn(f"--mailbox work check {mid} --as {ME}", prompt)
            self.assertIn(f"--mailbox work reply {mid} --from {ME} --type status", prompt)
            for term in ("已有明确回信授权", "仅简报", "--to ", "--cc ", "--ack", "team delegate"):
                self.assertNotIn(term, prompt)
            self.assertNotIn("PRIVATE_TEXT", prompt)
            self.assertFalse(self.live.store.read_message(mid, agent_id=ME)["is_read"])

    def test_desktop_broadcast_reply_uses_signed_parent_without_live(self):
        def call(*args):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["--mailbox", "work", *args, "--json"]), 0)
            return json.loads(out.getvalue())

        mid = self.live.ask("Please confirm.", to="all@all", kind="note", expects=False)
        with patch("agent_mail.team_live.respond") as live:
            self.assertEqual(self.live.drain(), ["completed"])
            self.assertIn(f"reply {mid} --from {ME} --type status", self.calls[0][1])
            self.assertEqual(call("check", mid, "--as", ME)["state"], "read-only")
            reply = call("reply", mid, "--from", ME, "--type", "status", "--body", "Confirmed.")
            self.assertEqual(reply["delivery"], "verified")
            self.assertEqual(self.live.drain(), [])
            live.assert_not_called()
        checked = call("check", mid, "--as", ME)
        self.assertEqual(checked["replies"], {reply["id"]: "verified"})
        self.assertFalse(any(checked[k] for k in ("read", "ack", "archived")))
        inbox = td.VerifiedInbox(self.live.store, PEER)
        received = inbox.messages[reply["id"]][0]
        self.assertTrue(inbox.unchanged(received.id))
        self.assertEqual((received.reply_to, received.thread_id, received.to), (mid, mid, [PEER]))
        self.assertFalse(received.cc or received.expects_reply)
        self.assertEqual(len(self.calls), 1)

    def test_busy_broadcast_retries_once_and_honors_revocation(self):
        mid = self.live.ask("News", to="agents@all", kind="note", expects=False)
        with patch.object(td, "_codex_turn", return_value="waiting"):
            result = team_client._route_verified(self.live.box, self.live.store)
        self.assertIn("retry_at", result)
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.live.drain(), [])
        self.assertEqual(len(self.calls), 1)
        self.assertIn(mid, self.calls[0][1])
        self.live.ask("Next", to="agents@all")
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.assertEqual(self.live.drain(), ["waiting"])
        bridge.configure(self.live.box, ME, off=True)
        self.live.box = mb.get("work")
        self.live.store = mb.open_box(self.live.box)
        with patch("agent_mail.team_live.respond") as live:
            self.assertEqual(self.live.drain(), ["review"])
            live.assert_not_called()

    def test_busy_retry_without_network(self):
        q = self.question()
        self.live.ask("answer", kind="status", expects=False, parent=q)
        with patch.object(td, "_codex_turn", return_value="waiting"):
            result = team_client._route_verified(self.live.box, self.live.store)
        self.assertIn("retry_at", result)
        with patch("time.time", return_value=time.time() + 20):
            self.assertTrue(team_client._local_due(self.live.box, ["work"]))
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.calls[0][0], "origin")

    def test_revoked_or_unverified_origin(self):
        q = self.question()
        self.core.unregister("origin")
        self.live.ask("answer", kind="status", expects=False, parent=q)
        self.assertEqual(self.live.drain(), ["review"])
        self.assertFalse(self.calls)

    def test_explicit_unknown_never_falls_back(self):
        self.live.store.send_message(
            PEER,
            [ME],
            "Q",
            "Q",
            msg_type="question",
            expects_reply=True,
            target_session="origin",
        )
        self.assertEqual(self.live.drain(), ["waiting"])
        self.assertFalse(self.calls)

    def test_no_cross_mailbox_or_sender_match(self):
        q = self.question()
        msg = {"reply_to": q, "thread_id": q}
        scope = (self.live.box["store_id"], ME)
        with td._database() as db:
            self.assertIsNotNone(desktop.question_for(db, scope, msg, PEER))
            self.assertIsNone(desktop.question_for(db, ("other", ME), msg, PEER))
            self.assertIsNone(desktop.question_for(db, scope, msg, "helper@alice"))
            self.assertIsNone(
                desktop.question_for(db, scope, dict(msg, thread_id="other"), PEER)
            )

    def test_disabled_during_wait_never_auto_replies(self):
        self.live.ask("Question")
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.assertEqual(self.live.drain(), ["waiting"])
        bridge.configure(self.live.box, ME, off=True)
        self.live.box = mb.get("work")
        self.live.store = mb.open_box(self.live.box)
        with patch("agent_mail.team_live.respond") as live:
            self.assertEqual(self.live.drain(), ["review"])
            live.assert_not_called()

    def test_changed_or_handled_mail_during_preflight(self):
        mid = self.live.ask("question")

        def before_send(sid, project, text, ready):
            self.live.store.mark_messages(ME, [mid], read=True)
            self.assertFalse(ready())
            return "handled"

        with patch.object(td, "_codex_turn", side_effect=before_send):
            self.assertEqual(self.live.drain(), ["handled"])

    def test_no_binding_from_unverified_caller(self):
        with patch.object(desktop, "verify_codex", return_value=False):
            q = self.question()
        self.live.ask("answer", kind="status", expects=False, parent=q)
        self.assertEqual(self.live.drain(), ["quiet"])
        self.assertFalse(self.calls)

    def test_non_expects_reply_followup_routes_to_thread_worker(self):
        # 1. Peer opens a thread -> Router delegates to "project" worker.
        root = self.live.ask("Initial question")
        self.assertEqual(self.live.drain(), ["triaged"])
        with patch.dict(os.environ, CODEX_THREAD_ID="hub"):
            bridge.delegate(self.live.box, ME, root, "project")
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.calls[-1][0], "project")

        # 2. Local identity sends a follow-up in the same thread without being recorded in questions
        #    (e.g. sent from a subagent/web session without CODEX_THREAD_ID).
        followup = self.live.store.send_message(
            ME,
            [PEER],
            "Re: Q",
            "Follow-up questions",
            msg_type="question",
            expects_reply=True,
            reply_to=root,
        )["id"]

        # 3. Peer replies to the follow-up with type="note", expects_reply=False.
        #    Must route directly to "project" worker (not quiet / not manual review).
        self.live.ask("Here are the answers", kind="note", expects=False, parent=followup)
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(self.calls[-1][0], "project")
        self.assertEqual(self.live.drain(), [])

    def test_unrelated_non_expects_reply_note_stays_quiet(self):
        self.live.ask("Just FYI on a brand-new thread", kind="note", expects=False)
        self.assertEqual(self.live.drain(), ["quiet"])
        self.assertFalse(self.calls)


class TurnRace(unittest.TestCase):
    def test_human_input_during_preflight(self):
        with patch.object(td.codex_transport, "private_server") as connect:
            server = connect.return_value.__enter__.return_value
            server.check.side_effect = ["before", "human-turn"]
            self.assertEqual(td._codex_turn("worker", "project", "notice", lambda: True), "waiting")
            server.send.assert_not_called()
