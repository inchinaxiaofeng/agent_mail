"""Compatibility and scope checks for opt-in MCP output in temporary stores."""

import json
import tempfile
import unittest
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail.mcp_server import AgentMailMCPServer
from agent_mail.store import MailStore, ValidationError
from tests import test_mailboxes, test_team_live as fixtures


def call(server, name, *, meta=None, error=False, **args):
    response = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args, "_meta": meta or {}},
    })["result"]
    if response["isError"] != error:
        raise AssertionError(response)
    return json.loads(response["content"][0]["text"])


def expand(row):
    """Reconstruct the original MCP record including its default omissions."""
    msg = dict(row)
    msg.setdefault("thread_id", msg["id"])
    msg.setdefault("type", "note")
    if "status" in msg:
        flags = msg.pop("status").split()
        for field in ("read", "acked", "replied"):
            msg["is_" + field] = field in flags
        msg["needs_reply"] = "needs_reply" in flags
        if "archived" in flags:
            msg["is_archived"] = True
    return msg


class InternalMCP(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = MailStore(temp.name, node="test")
        self.store.init()
        self.server = AgentMailMCPServer(self.store, "codex")

    def mail(self, to="codex", **args):
        return self.store.send_message("agy", to, "Review", "正文\n" * 500, **args)["id"]

    def test_batch_round_trip_and_one_scan(self):
        first = self.mail(msg_type="question", expects_reply=True)
        self.store.send_message("codex", None, "", "Answer", reply_to=first)
        second = self.mail(msg_type="blocker", priority="urgent", repo="team/demo", branch="dev",
                           commit="a3c12dc", touched_files=["tests/a.py"], refs=["ref:one"])
        self.store.mark_messages("codex", first, ack=True, archive=True)
        ids = [second, first, *[self.mail() for _ in range(13)]]
        expected = [call(self.server, "mail_read", msg_id=mid) for mid in ids]
        with patch.object(self.store, "_iter_message_files", wraps=self.store._iter_message_files) as scan, \
                patch.object(self.store, "_load_message_file", wraps=self.store._load_message_file) as read, \
                patch.object(self.store, "_load_merged_cursor", wraps=self.store._load_merged_cursor) as cursor:
            batch = call(self.server, "mail_read", msg_ids=ids)
            scan.assert_called_once()
            cursor.assert_called_once()
            self.assertEqual(read.call_count, len(ids) + 1)
        self.assertEqual([m["id"] for m in batch["messages"]], ids)
        self.assertNotIn("body", batch["common"])
        self.assertEqual([expand({**batch["common"], **row}) for row in batch["messages"]], expected)
        self.assertEqual([expand(call(self.server, "mail_read", msg_id=mid, compact=True))
                          for mid in ids], expected)
        self.assertEqual(self.store._load_merged_cursor("codex"), ({first}, {first}, {first}))

    def test_batch_scope_and_invalid_input(self):
        mid = self.mail()
        other = self.mail("cc")
        target = self.mail("codex#one")
        same = self.mail(target_session="one")
        different = self.mail(target_session="two")
        conflicting = self.mail("codex#one", target_session="two")
        for ids in ([], [mid] * 16, [mid, mid], [mid[:12]], [mid, other], [mid, target],
                    [target, different], [conflicting], [self.mail("all")],
                    [self.mail(["codex", "cc"])], [self.mail(cc=["cc"])], [None], "bad"):
            with self.subTest(ids=ids):
                failure = call(self.server, "mail_read", msg_ids=ids, error=True)
                self.assertNotIn("正文", str(failure))
        for args in ({"msg_id": mid}, {"mark_read": True}, {"ack": True},
                     {"force": True}, {"agent": "cc"}, {"store_id": "other"}):
            call(self.server, "mail_read", msg_ids=[mid], error=True, **args)
        for meta in ({}, {"threadId": ""}, {"threadId": "two"}, {"threadId": 1}):
            call(self.server, "mail_read", msg_ids=[target], meta=meta, error=True)
        for args in ({"target_session": "one"}, {"mailbox": "other"}, {"ack": "false"}):
            call(self.server, "mail_read", msg_ids=[target], error=True, **args)
        call(self.server, "mail_read", msg_ids=[mid, target], meta={"threadId": "one"}, error=True)
        batch = call(self.server, "mail_read", msg_ids=[target, same], meta={"threadId": "one"})
        self.assertEqual(len(batch["messages"]), 2)
        anon = AgentMailMCPServer(self.store)
        call(anon, "mail_read", msg_ids=[mid], error=True)
        call(anon, "mail_read", msg_ids=[mid], agent="codex")
        self.assertFalse(list(self.store.cursors_dir.glob("*.json")))

    def test_conflicting_ids_and_missing_records_are_rejected(self):
        mid = self.mail()
        other = self.mail()
        _, path = self.store._resolve_message(mid)
        duplicate = path.with_name(mid + "_duplicate.md")
        duplicate.write_bytes(path.read_bytes())
        call(self.server, "mail_read", msg_ids=[mid, other], error=True)
        duplicate.write_bytes(b"\xff")
        call(self.server, "mail_read", msg_ids=[mid, other], error=True)
        duplicate.unlink()
        path.write_text(path.read_text().replace(mid, other))
        call(self.server, "mail_read", msg_ids=[mid, other], error=True)
        path.unlink()
        call(self.server, "mail_read", msg_ids=[mid, other], error=True)

    def test_empty_common_is_still_a_mapping(self):
        first = self.mail("codex#one")
        other_node = MailStore(self.store.home, node="worker")
        with patch("agent_mail.store.utc_now_iso", return_value="2024-01-01T00:00:00Z"):
            second = other_node.send_message(
                "cc", "codex", "Other", "body", target_session="one", msg_type="question"
            )["id"]
        ids = [first, second]
        batch = call(self.server, "mail_read", msg_ids=ids, meta={"threadId": "one"})
        self.assertEqual(batch["common"], {})
        self.assertEqual([expand(r) for r in batch["messages"]],
                         [call(self.server, "mail_read", msg_id=mid) for mid in ids])

    def test_review_status_is_shared_across_read_modes(self):
        first, second = [self.mail(msg_type="question") for _ in range(2)]
        with patch.object(self.store, "_resolved_reviews", return_value={first}) as resolved:
            batch = call(self.server, "mail_read", msg_ids=[first, second])
            resolved.assert_called_once()
            rows = [expand({**batch["common"], **r}) for r in batch["messages"]]
            self.assertEqual([r["needs_reply"] for r in rows], [False, True])
            self.assertEqual(rows[0], call(self.server, "mail_read", msg_id=first))
            self.assertEqual(rows[:1], call(self.server, "mail_thread", thread_id=first)["messages"])

    def test_batch_rejects_raw_external_checkout(self):
        mid = self.mail()
        metadata = self.store._read_json(self.store.meta_path)
        self.store._atomic_write_json(self.store.meta_path, dict(metadata, external=True))
        call(self.server, "mail_read", msg_ids=[mid], error=True)

    def test_short_send_preserves_routing_and_ack_result(self):
        args = dict(to=["agy"], subject="Review", body="Full detail", target_session="one",
                    cc=["cc"], expects_reply=True)
        with patch("agent_mail.desktop.after_send") as route:
            sent = call(self.server, "mail_send", **args, compact=True, meta={"threadId": "worker"})
        self.assertEqual(sent, {"id": sent["id"], "from": "codex", "to": ["agy"], "cc": ["cc"],
                                "target_session": "one", "delivery": "local"})
        self.assertEqual(route.call_args.args[1]["subject"], "Review")
        self.assertTrue(route.call_args.args[1]["expects_reply"])
        self.assertEqual(route.call_args.kwargs["caller"], "worker")
        self.assertEqual(self.store.read_message(sent["id"])["body"].strip(), "Full detail")
        before = len(list(self.store.messages_dir.glob("*.md")))
        call(self.server, "mail_send", **args, compact="true", error=True)
        self.assertEqual(len(list(self.store.messages_dir.glob("*.md"))), before)
        parent = self.mail(msg_type="question")
        reply = call(self.server, "mail_send", reply_to=parent, body="Done",
                     ack_reply_to=True, compact=True)
        self.assertEqual(reply["acked_reply_to"], parent)
        self.assertEqual(reply["reply_to"], parent)
        self.assertEqual(reply["thread_id"], parent)
        self.assertEqual(reply["to"], ["agy"])
        parent = self.mail(msg_type="question")
        with patch.object(self.store, "mark_messages", side_effect=OSError("private detail")):
            saved = call(self.server, "mail_send", reply_to=parent, body="Reply",
                         ack_reply_to=True, compact=True)
        self.assertEqual(saved["ack_error"], "OSError")
        self.assertIn("only", saved["next"])
        self.assertEqual(self.store.read_message(saved["id"])["reply_to"], parent)
        self.assertNotIn("private detail", str(saved))


class SignedMCP(unittest.TestCase):
    def test_unsigned_external_mailbox_rejects_batches_and_resources(self):
        fixture = test_mailboxes.Mailboxes()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        server = AgentMailMCPServer(fixture.store)
        schema = next(t for t in server._tools if t["name"] == "mail_read")["inputSchema"]
        self.assertNotIn("msg_ids", schema["properties"])
        mid = fixture.send()["id"]
        call(server, "mail_read", msg_id=mid)
        call(server, "mail_read", msg_ids=[mid], error=True)
        response = server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "resources/read",
            "params": {"uri": "agent-mail://message/" + mid},
        })
        self.assertEqual(response["error"]["message"], "No external resources")

    def test_batch_honors_verified_scope_and_rejects_tampering(self):
        fixture = fixtures.Live()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        ids = [fixture.ask("First"), fixture.ask("Second")]
        foreign = fixture.ask("Hidden", to="helper@alice")
        server = AgentMailMCPServer(fixture.store, fixtures.ME)
        with self.assertRaises(ValidationError):
            fixture.store.read_direct_batch(ids, fixtures.ME)
        batch = call(server, "mail_read", msg_ids=ids)
        self.assertEqual(batch["identity"], fixtures.ME)
        self.assertEqual(batch["store_id"], fixture.box["store_id"])
        self.assertEqual(batch["mailbox"], fixture.box["alias"])
        data = batch["data"]
        expected = [call(server, "mail_read", msg_id=mid)["data"] for mid in ids]
        self.assertEqual([expand({**data["common"], **row}) for row in data["messages"]], expected)
        for options in ({"agent": "helper@alice"}, {"store_id": "other"}, {"mark_read": True}):
            call(server, "mail_read", msg_ids=ids, error=True, **options)
        call(server, "mail_read", msg_ids=[ids[0], foreign], error=True)
        call(server, "mail_send", compact=True, error=True)
        self.assertFalse(list(fixture.store.cursors_dir.glob("*.json")))
        _, path = fixture.store._resolve_message(ids[1])
        path.write_text("Tampered")
        call(server, "mail_read", msg_ids=ids, error=True)
        self.assertTrue(mb.get("work")["enabled"])
