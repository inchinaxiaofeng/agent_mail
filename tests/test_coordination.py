"""No remote accounts. Exercise public CLI, local registry and real signed Git fixtures."""

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from agent_mail import agy_desktop, cli, desktop, hub, team_desktop, waiting
from agent_mail import mailboxes as mb
from agent_mail import team_delivery as td
from agent_mail.store import MailStore, ValidationError
from tests import test_agy_team_desktop as agy
from tests import test_team_desktop as team
from tests.test_hub import DISC, ENV, REPO, remote


def note(rev, text, base=0, key="path", login="bob", op="put", **extra):
    return dict(
        author={"login": login, "id": "U-" + login},
        body=f"[amail-board:v1 {key} {op} {base}]\n{text}",
        url=DISC["url"] + "#discussioncomment-" + str(rev),
        isMinimized=False,
        lastEditedAt=None,
        **extra,
    )


class Board(unittest.TestCase):
    def setUp(self):
        self.rows = []
        self.writes = []
        self.page_size = 40
        self.lost = False

        def github(path, token, payload=None, *, writing=False):
            if path == "user":
                return {"login": "bob", "node_id": "U-bob"}
            if path == "graphql":
                if writing:
                    self.assertEqual(token, ENV["AMAIL_HUB_WRITE_TOKEN"])
                    self.writes.append(payload)
                    record = dict(
                        note(len(self.rows) + 1, "-"),
                        body=payload["variables"]["i"]["body"],
                    )
                    self.rows.append(record)
                    if self.lost:
                        raise ValidationError("missing")
                    return {"data": {"addDiscussionComment": {"comment": record}}}
                if "isMinimized" in payload["query"]:
                    self.assertEqual(token, ENV["AMAIL_HUB_TOKEN"])
                    start = int(payload["variables"]["after"] or 0)
                    end = start + self.page_size
                    page = {"hasNextPage": end < len(self.rows), "endCursor": str(end)}
                    group = {
                        "nodes": self.rows[start:end],
                        "totalCount": len(self.rows),
                        "pageInfo": page,
                    }
                    return {
                        "data": {
                            "repository": {
                                "nameWithOwner": REPO,
                                "discussion": dict(
                                    DISC, id="D", locked=False, comments=group
                                ),
                            }
                        }
                    }
            return remote(path, token, payload, writing=writing)

        self.net = patch.object(hub, "request", side_effect=github)
        self.client = self.net.start()
        self.addCleanup(self.net.stop)
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

    def run_board(self, *args, text="initial", ok=True):
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(text)), redirect_stdout(out):
            rc = cli.main(["board", REPO, "3", "--json", *map(str, args)])
        self.assertEqual(rc == 0, ok, out.getvalue())
        return json.loads(out.getvalue())

    def update(self, base, text, action="put", **kwargs):
        return self.run_board(
            "--action",
            action,
            "--key",
            "path",
            "--base",
            base,
            "--body-file",
            "-",
            "--publish-as",
            "bob",
            text=text,
            **kwargs,
        )

    def test_publish_read_correct_withdraw_and_restore(self):
        plan = self.run_board(
            "--action", "put", "--key", "path", "--base", 0, "--body-file", "-"
        )
        self.assertFalse(plan["published"])
        self.client.assert_not_called()
        self.assertEqual(self.update(0, "initial")["rev"], 1)
        self.assertEqual(self.update(1, "corrected")["state"], "current")
        self.assertEqual([i["text"] for i in self.run_board()["items"]], ["corrected"])
        self.update(1, "stale", ok=False)
        self.assertEqual(self.update(2, "reverted", "withdraw")["state"], "withdrawn")
        self.assertFalse(self.run_board()["items"])
        self.update(3, "confirmed")
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(self.run_board()["items"][0]["text"], "confirmed")
        self.assertEqual(len(self.run_board("--history")["items"]), 4)

    def test_same_key_different_people_conflicts_and_pagination(self):
        self.page_size = 2
        self.rows = [
            note(1, "early"),
            note(2, "private match", 1),
            note(3, "stale", 1),
            note(4, "different", login="alice"),
            note(5, "hijack", 2, login="alice"),
            dict(note(6, "hidden"), isMinimized=True),
            dict(note(7, "edited"), lastEditedAt="x"),
            dict(note(8, "ignore"), body="free chat"),
        ]
        result = self.run_board()
        self.assertEqual(
            [r["text"] for r in result["items"]], ["different", "private match"]
        )
        self.assertEqual(result["warnings"], 4)
        self.assertEqual(self.run_board("--focus", "private match")["matched"], 1)
        self.assertNotIn("private match", str(self.client.call_args_list))
        self.assertNotIn("hidden", str(self.run_board("--history")))

    def test_damaged_update_hides_previous_version(self):
        self.rows = [note(1, "old"), dict(note(2, "replacement", 1), isMinimized=True)]
        result = self.run_board()
        self.assertEqual(result["warnings"], 1)
        self.assertFalse(result["items"])

    def test_partial_or_foreign_discussion_never_becomes_current(self):
        self.rows = [note(1, "old"), note(1, "duplicate")]
        self.run_board(ok=False)
        self.rows = [
            dict(note(1, "old"), url="https://example.org/#discussioncomment-1")
        ]
        self.run_board(ok=False)
        self.rows = [note(i, "x") for i in range(1, 202)]
        self.run_board(ok=False)
        self.assertFalse(self.writes)

    def test_full_discussion_stays_readable(self):
        self.rows = [note(i, "body", key=f"k-{i}") for i in range(1, 201)]
        self.assertEqual(self.run_board()["matched"], 200)
        self.update(0, "would overflow", ok=False)
        self.assertFalse(self.writes)

    def test_lost_response_is_not_retried(self):
        self.lost = True
        self.assertIn("勿重复", self.update(0, "published", ok=False)["message"])
        self.update(0, "published", ok=False)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.run_board()["matched"], 1)

    def test_invalid_fields_no_request(self):
        self.run_board("--publish-as", "bob", ok=False)
        self.update(0, "empty", "withdraw", ok=False)
        self.update(0, "two\nlines", ok=False)
        self.client.assert_not_called()


class InternalWait(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.store = MailStore(home.name)
        self.store.init()
        env = patch.dict(os.environ, CODEX_THREAD_ID="caller", AGENT_MAIL_AGENT="")
        env.start()
        self.addCleanup(env.stop)
        self.core = desktop.Desktop(self.store, "codex")
        self.core.register("caller", self.store.home, replies_only=True)
        with patch.object(desktop, "verify_codex", return_value=True):
            q = self.store.send_message(
                "codex", ["agy"], "Q", "ask", msg_type="question"
            )
            desktop.after_send(self.store, q)
        self.mid = q["id"]

    def state(self):
        return waiting.status(self.store, "codex", self.mid)["state"]

    def test_registered_reply_no_extra_consumer(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(
                ["wait", self.mid, "--as", "codex", "--home", str(self.store.home)]
            )
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["state"], "waiting")

        def respond(text):
            return self.store.send_message(
                "agy", ["codex"], "", text, msg_type="status", reply_to=self.mid
            )

        self.assertIsNone(self.core.route(respond("收到")))
        self.assertEqual(self.state(), "waiting")
        answer = respond("6")
        self.assertTrue(self.core.reserve(answer, self.core.route(answer)))
        self.assertEqual(self.state(), "dispatching")
        self.assertTrue(self.core.finish(answer["id"], "busy"))
        self.assertEqual(self.state(), "queued")
        self.assertTrue(self.core.reserve(answer, self.core.route(answer)))
        self.assertTrue(self.core.finish(answer["id"], "delivered"))
        self.assertEqual(self.state(), "notified")
        self.assertIsNone(self.core.route(respond("extra")))
        self.assertFalse(
            self.store.read_message(answer["id"], agent_id="codex")["is_read"]
        )

    def test_wrong_origin_or_revocation(self):
        self.core.register("other", self.store.home)
        with (
            patch.dict(os.environ, CODEX_THREAD_ID="other"),
            self.assertRaises(ValidationError),
        ):
            self.state()
        self.core.unregister("caller")
        with self.assertRaises(ValidationError):
            self.state()


class TeamWait(unittest.TestCase):
    setUp = team.TeamDesktop.setUp
    enable = team.TeamDesktop.enable
    question = team.TeamDesktop.question

    def test_interrupted_adapter_is_not_delivery(self):
        q = self.question()
        self.live.ask("5", kind="note", expects=False, parent=q)
        with patch.object(td, "_codex_turn", side_effect=TimeoutError):
            self.assertEqual(self.live.drain(), ["review"])
        self.assertEqual(waiting.status(self.live.store, team.ME, q)["state"], "review")
        self.assertFalse(self.live.drain())

    def test_verified_reply_reserved_then_delivered(self):
        q = self.question()

        def view():
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    ["--mailbox", "work", "wait", q, "--as", team.ME, "--json"]
                )
            self.assertEqual(rc, 0, out.getvalue())
            return json.loads(out.getvalue())

        self.assertEqual(view()["state"], "waiting")
        self.live.ask("收到", kind="note", expects=False, parent=q)
        self.assertEqual(self.live.drain(), ["quiet"])
        self.assertEqual(view()["state"], "waiting")
        answer = self.live.ask("5", kind="note", expects=False, parent=q)
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.assertEqual(self.live.drain(), ["waiting"])
        self.assertEqual(view()["state"], "queued")
        self.assertEqual(self.live.drain(), ["completed"])
        self.assertEqual(view(), {"id": q, "state": "notified", "answer": answer})
        self.live.ask("again", kind="note", expects=False, parent=q)
        self.assertEqual(self.live.drain(), ["handled"])
        self.assertEqual(view()["answer"], answer)
        self.assertEqual([sid for sid, _ in self.calls], ["origin"])


class AgyTeamWait(unittest.TestCase):
    def setUp(self):
        self.live = agy.AgyDesktopRouter()
        self.addCleanup(self.live.doCleanups)
        self.live.setUp()
        # Both identities can have the same local session ID. Never borrow
        # another agent's registration, question or cancellation.
        codex = desktop.Desktop(MailStore(), "codex")
        codex.register("hub", self.live.root, role="router")
        codex.register(agy.REPLIES_SID, self.live.root, replies_only=True)
        team_desktop.configure(self.live.box, agy.CDX)
        self.live.box = mb.get("work")
        self.live.store = mb.open_box(self.live.box)
        env = {"ANTIGRAVITY_PROJECT_ID": "proj-1"}
        for change in (
            patch.dict(
                os.environ,
                ANTIGRAVITY_CONVERSATION_ID=agy.REPLIES_SID,
                CODEX_THREAD_ID=agy.REPLIES_SID,
                AGENT_MAIL_AGENT="",
            ),
            patch.object(agy_desktop, "_lookup", return_value=(env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge", return_value=self.live._meta()),
        ):
            change.start()
            self.addCleanup(change.stop)
        verify = patch.object(
            desktop, "verified_session",
            side_effect=lambda agent, workspace: desktop.current_session(agent),
        )
        self.verify = verify.start()
        self.addCleanup(verify.stop)
        self.mid = self.command(
            "send", "--from", agy.AGY, "--to", agy.CDX, "--type", "question",
            "--expects-reply", "--subject", "Q", "--body", "2+3?", "--confirm",
        )["id"]

    def command(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--mailbox", "work", *args, "--json"])
        self.assertEqual(rc, 0, out.getvalue())
        return json.loads(out.getvalue())

    def wait(self, *args):
        return self.command("wait", self.mid, "--as", agy.AGY, *args)

    def reply(self):
        answer = self.live.store.send_message(
            agy.CDX, [agy.AGY], "Re: Q", "5", msg_type="status", reply_to=self.mid
        )
        self.assertEqual(answer["delivery"], "verified")
        return answer["id"]

    def test_wait_tracks_signed_reply_in_original_session(self):
        self.assertEqual(self.wait(), {"id": self.mid, "state": "waiting"})
        answer = self.reply()
        (row,) = self.live._drain()
        self.assertEqual((row["session"], row["reason"]), (agy.REPLIES_SID, "answer"))
        self.assertEqual(self.wait(), {"id": self.mid, "state": "notified", "answer": answer})
        self.verify.assert_not_called()
        with self.assertRaises(ValidationError):
            waiting.status(self.live.store, agy.AGY, self.mid, cancel=True)

    def test_timeout_suppresses_late_reply(self):
        result = self.wait("--timeout", "5m")
        self.verify.assert_called_once_with("agy", str(self.live.root))
        self.assertEqual(result["state"], "waiting")
        self.assertEqual(self.wait(), result)
        self.reply()
        with patch.object(time, "time", return_value=result["deadline"] + 1):
            self.assertEqual(self.wait()["state"], "expired")
            with patch.object(agy_desktop, "send_turn") as send:
                self.assertEqual([r["state"] for r in self.live._drain()], ["handled"])
                send.assert_not_called()

    def test_cancel_queued_answer(self):
        self.reply()
        with patch.object(agy_desktop, "send_turn", return_value="waiting"):
            self.assertEqual([r["state"] for r in self.live._drain()], ["waiting"])
        self.assertEqual(self.wait()["state"], "queued")
        self.assertEqual(self.wait("--cancel")["state"], "cancelled")
        self.verify.assert_called_once_with("agy", str(self.live.root))
        self.assertEqual(self.wait()["state"], "cancelled")
        self.assertFalse(self.live._drain())

    def test_revoked_agy_worker_cannot_use_codex_registration(self):
        self.live.core.unregister(agy.REPLIES_SID)
        for options in ({}, {"cancel": True}):
            with self.assertRaises(ValidationError):
                waiting.status(self.live.store, agy.AGY, self.mid, **options)

    def test_wrong_worker_identity_or_disabled_router(self):
        for options in ({}, {"timeout": "5m"}, {"cancel": True}):
            with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=agy.WORKER_SID):
                with self.assertRaises(ValidationError):
                    waiting.status(self.live.store, agy.AGY, self.mid, **options)
            with self.assertRaises(ValidationError):
                waiting.status(self.live.store, agy.CDX, self.mid, **options)
        with patch.object(desktop, "verified_session", return_value=agy.WORKER_SID):
            with self.assertRaises(ValidationError):
                waiting.status(self.live.store, agy.AGY, self.mid, cancel=True)
        self.assertEqual(self.wait(), {"id": self.mid, "state": "waiting"})
        team_desktop.configure(self.live.box, agy.AGY, off=True)
        with self.assertRaises(ValidationError):
            waiting.status(mb.open_box(mb.get("work")), agy.AGY, self.mid)
