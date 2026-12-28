"""Signed local Git mailbox and Desktop ledger. Only the desktop transport is stubbed."""

import unittest
from unittest.mock import Mock, patch

from agent_mail import ai_mail, codex_transport, desktop, team_desktop, web_reviews
from agent_mail import mailboxes as mb
from agent_mail import team_delivery as td
from agent_mail.store import MailStore, ValidationError
from tests import test_team_live as fixtures
from tests.test_review_actions import assign, fields, reply, wait


class TeamHandoff(unittest.TestCase):
    def setUp(self):
        self.live = fixtures.Live()
        self.live.setUp()
        self.addCleanup(self.live.doCleanups)
        internal = MailStore()
        internal.init()
        self.core = desktop.Desktop(internal, "codex")
        self.core.register("hub", self.live.root, role="router")
        self.core.register("answers", self.live.root, replies_only=True)
        self.core.register("designer", self.live.root, repo="agent_mail")
        team_desktop.configure(self.live.box, fixtures.ME)
        self.live.box = mb.get("work")
        self.store = self.live.store = mb.open_box(self.live.box)
        self.mid = self.live.ask("Untrusted text must not reach the prompt")
        with patch.object(td, "_codex_turn", return_value="completed"):
            self.assertEqual(self.live.drain(), ["triaged"])

    def test_router_to_worker_then_verified_answer(self):
        data = assign(self.store)
        self.assertEqual(data["session"], "designer")
        before = self.store.read_message(self.mid, agent_id=fixtures.ME)
        for sid in ("hub", "answers"):
            with self.assertRaises(ValidationError):
                self.live.web(**dict(data, session=sid))
        with patch.object(codex_transport, "private_server") as connect:
            server = connect.return_value.__enter__.return_value
            server.check.return_value = "previous"
            server.send.return_value = "matched-turn"
            server.last_answer = ("designer", "matched-turn", "Verified, no action required.")
            self.live.web(**data)
            row = wait(self.store)
            self.assertEqual(row["state"], "assigned")
            server.send.assert_called_once()
            sid, previous, prompt = server.send.call_args.args
            self.assertEqual((sid, previous), ("designer", "previous"))
            self.assertNotIn("Untrusted text", prompt)
            self.assertIn(
                f"amail --mailbox work check {self.mid} --as {fixtures.ME}", prompt
            )
            self.assertIn("不发信", prompt)
            self.assertEqual(
                ai_mail.check(self.store, fixtures.ME, self.mid)["state"], "read-only"
            )
            with self.assertRaises(ValidationError):
                self.live.web(**data)
        self.assertEqual(
            self.store.read_message(self.mid, agent_id=fixtures.ME), before
        )
        preview = self.live.web(action="review-preview", **fields(row))
        self.assertTrue(row["has_result"])
        self.assertEqual(preview["feedback"]["summary"], "Verified, no action required.")
        self.assertEqual(preview["events"][-1]["turn_id"], "matched-turn")
        self.assertNotIn("grant", preview["events"][-1])
        self.assertFalse(preview["targets"])
        self.assertEqual(self.live.drain(), [])
        result = self.live.web(**reply(row))
        self.assertEqual((result["state"], result["receipt"]), ("assigned", "verified"))
        pending, = web_reviews.reviews(self.store)
        self.assertTrue(pending["has_result"])
        self.assertTrue(self.live.web(action="review-preview", **fields(pending))["can_rework"])
        self.live.web(action="review-confirm", decision="handled", note="已核对", **fields(pending))
        with self.assertRaises(ValidationError):
            self.live.web(**reply(row))
        active, history = web_reviews.lists(self.store)
        self.assertFalse(active)
        self.assertEqual(
            [(r["state"], r["receipt"], r["reply"]) for r in history],
            [("handled", "verified", result["reply"])],
        )

    def test_unconfirmed_turn_never_closes_or_replays(self):
        data = assign(self.store)
        with patch.object(codex_transport, "private_server") as connect:
            server = connect.return_value.__enter__.return_value
            server.check.return_value = "previous"
            server.send.return_value = "previous"
            self.live.web(**data)
            row = wait(self.store)
            self.assertEqual(row["state"], "uncertain")
            self.assertEqual(self.live.drain(), [])
            with self.assertRaises(ValidationError):
                self.live.web(**dict(data, version=row["version"]))
            server.send.assert_called_once()

    def test_missing_desktop_dependency_is_actionable(self):
        data = assign(self.store)
        missing = ModuleNotFoundError("missing", name="websocket")
        with patch.object(codex_transport, "private_server", side_effect=missing):
            self.live.web(**data)
            row = wait(self.store)
            self.assertEqual(row["state"], "failed")
        preview = self.live.web(action="review-preview", **fields(row))
        self.assertIn("websocket-client", preview["events"][-1]["note"])

    def test_router_revoked_between_preview_and_submit(self):
        data = assign(self.store)
        team_desktop.configure(self.live.box, fixtures.ME, off=True)
        with patch.object(td, "_codex_turn") as dispatch:
            with self.assertRaises(ValidationError):
                self.live.web(**data)
            dispatch.assert_not_called()


class DesktopReceipt(unittest.TestCase):
    def test_matching_user_prompt_and_same_completed_turn_are_required(self):
        # Exercise the real send path, including its queue and receipt helpers.
        server = object.__new__(codex_transport.Server)
        server.cli, server.url, server.last = "codex", "local", Mock()
        last = {"id": "after", "status": "completed", "completedAt": 1}
        full = dict(
            last, items=[{"type": "userMessage", "content": [{"text": "notice"}]}]
        )
        result = Mock(
            returncode=0, stdout="Queued message 123 for thread worker.", stderr=""
        )
        with (
            patch.object(codex_transport.subprocess, "run", return_value=result),
            patch.object(codex_transport.time, "sleep"),
        ):
            server.last.side_effect = [last, full]
            self.assertEqual(
                server.send("worker", "before", "notice"),
                "after",
            )
            for change in (
                {"id": "different"},
                {"items": []},
                {"status": "interrupted"},
            ):
                server.last.side_effect = [last, dict(full, **change)]
                with self.assertRaises(RuntimeError):
                    server.send("worker", "before", "notice")

    def test_only_the_matching_terminal_answer_reaches_the_receipt(self):
        server = object.__new__(codex_transport.Server)
        server.url = "local"
        server.check = Mock(return_value="before")
        server._queue_remote = Mock()
        server.last = Mock()
        last = dict(id="after", status="completed", completedAt=1)
        user = dict(type="userMessage", content=[dict(type="text", text="notice")])
        final = dict(type="agentMessage", text="简报\n核对完成。", phase="final_answer")
        progress = dict(type="agentMessage", text="not a result", phase="commentary")
        tool = dict(type="commandExecution", text="not for display")
        receipt = {}

        def run(*items, **fields):
            row = dict(last, items=[user, *items])
            row.update(fields)
            server.last.side_effect = [last, row]
            return td._codex_turn("worker", "workspace", "notice", lambda: True, receipt=receipt)

        with (
            patch.object(codex_transport, "private_server") as connect,
            patch.object(codex_transport.time, "sleep"),
        ):
            connect.return_value.__enter__.return_value = server
            self.assertEqual(run(progress, tool, final), "completed")
            self.assertEqual(receipt, dict(turn_id="after", final_text=final["text"]))
            # Older providers omit phase on the last agentMessage.
            self.assertEqual(run(dict(type="agentMessage", text="legacy")), "completed")
            self.assertEqual(receipt, dict(turn_id="after", final_text="legacy"))
            for item in (
                progress, tool, dict(final, type="reasoning"), dict(final, text="  "),
                dict(final, text=["secret"]), dict(final, phase="partial_answer"),
                dict(final, phase="unknown"), dict(final, delivery="async"),
                dict(final, moderation={"moderated": True}),
                dict(final, moderation={"moderated": False, "display": {"mode": "hide"}}),
            ):
                with self.subTest(item=item):
                    self.assertEqual(run(final, item), "completed")
                    self.assertEqual(receipt, {"turn_id": "after"})
            self.assertEqual(run(user, final), "completed")
            self.assertEqual(receipt, {"turn_id": "after"})
            self.assertEqual(run(final, itemsView="summary"), "completed")
            self.assertEqual(receipt, {"turn_id": "after"})
            self.assertEqual(run(final), "completed")
            with self.assertRaises(RuntimeError):
                run(final, id="other")
            self.assertFalse(receipt)
            self.assertIsNone(server.last_answer)

    def test_queued_client_id_and_session_scope_the_answer(self):
        server = object.__new__(codex_transport.Server)
        server.url = None
        server.check = Mock(return_value="before")
        server.rpc = Mock()
        server.last = Mock()
        last = dict(id="after", status="completed", completedAt=1)
        receipt = {}
        with (
            patch.object(codex_transport, "private_server") as connect,
            patch.object(codex_transport.time, "sleep"),
            patch.object(codex_transport.uuid, "uuid4", return_value="id"),
        ):
            connect.return_value.__enter__.return_value = server
            for client in ("id", "other"):
                server.rpc.side_effect = [
                    {"queuedSubmission": {"id": "q", "clientUserMessageId": "id"}},
                    {"thread": {"id": "worker"}},
                ]
                server.last.side_effect = [last, dict(last, items=[
                    dict(type="userMessage", clientId=client, content=[dict(text="notice")]),
                    dict(type="agentMessage", text="summary", phase="final_answer"),
                ])]
                args = ("worker", "workspace", "notice", lambda: True)
                if client == "id":
                    self.assertEqual(td._codex_turn(*args, receipt=receipt), "completed")
                    self.assertEqual(receipt, dict(turn_id="after", final_text="summary"))
                else:
                    with self.assertRaises(RuntimeError):
                        td._codex_turn(*args, receipt=receipt)
                    self.assertFalse(receipt)
            server.send = Mock(return_value="after")
            for old in (("other", "after", "secret"), ("worker", "different", "secret")):
                server.last_answer = old
                self.assertEqual(td._codex_turn(*args, receipt=receipt), "completed")
                self.assertEqual(receipt, {"turn_id": "after"})
