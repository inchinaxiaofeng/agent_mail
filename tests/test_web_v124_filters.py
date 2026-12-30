"""Tests for v1.24 Wave 1: system control message filtering and decoupled attention/unread counts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_mail.store import MailStore
from tests.test_web import _LiveWebServerMixin


class TestWebSystemFilteringAndAttention(unittest.TestCase, _LiveWebServerMixin):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "mail"
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.server, self.thread, self.base_url = self._start_server(self.home)
        self.addCleanup(self._stop_server, self.server, self.thread)

    def test_system_control_messages_excluded_from_counts_and_default_views(self) -> None:
        # 1. Directory broadcast (amail:directory:v1 in refs)
        dir_msg = self.store.send_message(
            from_agent="agy",
            to=["human"],
            subject="Member profile update",
            body=json.dumps({"kind": "profile", "username": "alice", "display_name": "Alice", "agents": []}),
            msg_type="note",
            refs=["amail:directory:v1"],
        )
        # 2. Invite control message ([amail-invite:v1] prefix)
        inv_msg = self.store.send_message(
            from_agent="cc",
            to=["human"],
            subject="[amail-invite:v1] Join discussion #12",
            body="Invite payload",
            msg_type="question",
            expects_reply=True,
        )
        # 3. Ordinary unread note
        note_msg = self.store.send_message(
            from_agent="codex",
            to=["human"],
            subject="FYI build green",
            body="All checks passed.",
            msg_type="status",
            expects_reply=False,
        )

        # Overview counts: only note_msg is unread; none are actionable attention
        status, ov = self._request_json(self.base_url, "GET", "/api/overview", params={"agent": "human"})
        self.assertEqual(status, 200)
        self.assertEqual(ov["counts"]["unread"], 1)
        self.assertEqual(ov["counts"]["attention"], 0)
        self.assertEqual(ov["counts"]["total_messages"], 1)

        # Default inbox view excludes system messages and reports them in system_notices
        status, inbox = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "inbox"}
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in inbox["messages"]], [note_msg["id"]])
        self.assertEqual(inbox["system_notice_count"], 2)
        self.assertEqual({n["id"] for n in inbox["system_notices"]}, {dir_msg["id"], inv_msg["id"]})

        # include_system=1 restores system control messages in inbox
        status, inbox_all = self._request_json(
            self.base_url,
            "GET",
            "/api/messages",
            params={"agent": "human", "view": "inbox", "include_system": "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            {m["id"] for m in inbox_all["messages"]},
            {dir_msg["id"], inv_msg["id"], note_msg["id"]},
        )
        self.assertEqual(inbox_all["system_notice_count"], 0)

        # Attention view never includes system control messages even with expects_reply=True
        status, att = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(att["messages"], [])

    def test_attention_decoupled_from_ordinary_unread(self) -> None:
        # Non-actionable unread messages: note, status, decision (normal priority, expects_reply=False)
        m_note = self.store.send_message("agy", ["human"], "Daily note", "Just FYI", msg_type="note")
        m_status = self.store.send_message("cc", ["human"], "Progress update", "Step 2 done", msg_type="status")
        m_dec = self.store.send_message("codex", ["human"], "Decision log", "Picked option A", msg_type="decision")

        # Actionable messages:
        # - expects_reply=True on a note
        m_reply = self.store.send_message("agy", ["human"], "Need confirm", "Please confirm", msg_type="note", expects_reply=True)
        # - blocker type
        m_blocker = self.store.send_message("cc", ["human"], "CI blocked", "Need unblock", msg_type="blocker")
        # - review.request type
        m_review = self.store.send_message("codex", ["human"], "Review PR", "Please review", msg_type="review.request")
        # - high priority note
        m_high = self.store.send_message("agy", ["human"], "High priority FYI", "Important", msg_type="note", priority="high")
        # - urgent priority status
        m_urgent = self.store.send_message("cc", ["human"], "Urgent alert", "Disk 98%", msg_type="status", priority="urgent")

        status, ov = self._request_json(self.base_url, "GET", "/api/overview", params={"agent": "human"})
        self.assertEqual(status, 200)
        self.assertEqual(ov["counts"]["unread"], 8)
        self.assertEqual(ov["counts"]["attention"], 5)

        status, att = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        expected_actionable = {m_reply["id"], m_blocker["id"], m_review["id"], m_high["id"], m_urgent["id"]}
        self.assertEqual({m["id"] for m in att["messages"]}, expected_actionable)

        # Non-actionable unread messages appear in inbox
        status, inbox = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "inbox"}
        )
        self.assertEqual(status, 200)
        self.assertTrue({m_note["id"], m_status["id"], m_dec["id"]}.issubset({m["id"] for m in inbox["messages"]}))

        # Marking an actionable message as read keeps it in attention until acked/replied/archived
        self.store.mark_messages("human", [m_high["id"]], read=True, ack=False)
        status, att_after_read = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        self.assertIn(m_high["id"], {m["id"] for m in att_after_read["messages"]})

        # Acking m_high removes it from attention
        self.store.mark_messages("human", [m_high["id"]], read=True, ack=True)
        status, att_after_ack = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        self.assertNotIn(m_high["id"], {m["id"] for m in att_after_ack["messages"]})


if __name__ == "__main__":
    unittest.main()
