"""Wave 2 (Item 3): Agy MCP per-call caller identity, auto-binding, and batch read isolation."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agent_mail import agy_desktop
from agent_mail.desktop import Desktop, verify_agy
from agent_mail.mcp_server import AgentMailMCPServer, _resolve_caller_session
from agent_mail.store import MailStore

SID_A = "11111111-1111-4111-8111-111111111111"
SID_B = "22222222-2222-4222-8222-222222222222"
SID_ROUTER = "33333333-3333-4333-8333-333333333333"
SID_UNREG = "44444444-4444-4444-8444-444444444444"


def mcp_call(server: AgentMailMCPServer, name: str, *, meta=None, error: bool = False, **args):
    params = {"name": name, "arguments": args}
    if meta is not None:
        params["_meta"] = meta
    resp = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": params,
    })["result"]
    if resp["isError"] != error:
        raise AssertionError(f"Expected isError={error}, got: {resp}")
    return json.loads(resp["content"][0]["text"])


class AgyWave2MCPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "mail"
        self.ws_a = self.root / "ws-a"
        self.ws_b = self.root / "ws-b"
        self.ws_a.mkdir()
        self.ws_b.mkdir()
        self.store = MailStore(home=self.home, node="test")
        self.store.init()
        self.core = Desktop(self.store, "agy")
        self.core.register(SID_A, self.ws_a, repo="demo-a", keywords=["alpha"])
        self.core.register(SID_B, self.ws_b, repo="demo-b", keywords=["beta"])
        self.server = AgentMailMCPServer(self.store, "agy")

    def _questions(self):
        with closing(sqlite3.connect(self.core.path)) as db:
            db.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in db.execute(
                    "SELECT mid, tid, sid, peer, answer FROM questions WHERE store=? AND agent=?",
                    self.core.scope,
                )
            ]

    def test_tool_schemas_expose_caller_session(self):
        tools = {t["name"]: t for t in self.server._tools}
        for name in ("mail_send", "mail_read"):
            props = tools[name]["inputSchema"]["properties"]
            self.assertIn("caller_session", props)
            self.assertEqual(props["caller_session"]["type"], "string")

    def test_resolve_caller_session_precedence(self):
        self.assertEqual(
            _resolve_caller_session(
                {"conversationId": SID_A, "threadId": SID_B},
                {"caller_session": SID_UNREG},
            ),
            SID_A,
        )
        self.assertEqual(
            _resolve_caller_session(
                {"threadId": SID_B},
                {"caller_session": SID_UNREG},
            ),
            SID_B,
        )
        self.assertEqual(
            _resolve_caller_session(
                {"conversationId": "   ", "threadId": SID_B},
                {"caller_session": SID_UNREG},
            ),
            SID_B,
        )
        self.assertEqual(
            _resolve_caller_session({}, {"caller_session": SID_A}),
            SID_A,
        )
        self.assertIsNone(_resolve_caller_session(None, {}))

    def test_agy_mail_send_meta_conversation_id_binds_and_records_question(self):
        with (
            patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=SID_B),
            patch.object(agy_desktop, "verify", return_value=True) as mock_verify,
        ):
            sent = mcp_call(
                self.server,
                "mail_send",
                meta={"conversationId": SID_A},
                to=["codex"],
                msg_type="question",
                subject="Wave2",
                body="Please confirm",
                expects_reply=True,
            )
            mock_verify.assert_called_once_with(SID_A, str(self.ws_a.resolve()))

        qid = sent["id"]
        self.assertNotIn(SID_A, json.dumps(sent))
        questions = self._questions()
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["mid"], qid)
        self.assertEqual(questions[0]["tid"], qid)
        self.assertEqual(questions[0]["sid"], SID_A)
        self.assertEqual(questions[0]["peer"], "codex")

        # Answer from codex routes directly back to SID_A as an answer.
        reply = self.store.send_message("codex", ["agy"], "", "Confirmed", reply_to=qid, msg_type="status")
        choice = self.core.route(reply)
        self.assertEqual(choice, {"session_id": SID_A, "role": "worker", "reason": "answer", "source": "sent"})
        self.assertEqual(self.core.owner(reply), SID_A)

    def test_agy_mail_send_meta_thread_id_binds_and_records_question(self):
        with patch.object(agy_desktop, "verify", return_value=True) as mock_verify:
            sent = mcp_call(
                self.server,
                "mail_send",
                meta={"threadId": SID_B},
                to=["codex"],
                msg_type="question",
                subject="Via threadId",
                body="Check this",
                expects_reply=True,
            )
            mock_verify.assert_called_once_with(SID_B, str(self.ws_b.resolve()))

        qid = sent["id"]
        questions = self._questions()
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["sid"], SID_B)
        reply = self.store.send_message("codex", ["agy"], "", "Done", reply_to=qid)
        self.assertEqual(self.core.owner(reply), SID_B)

    def test_agy_mail_send_caller_session_binds_when_registered_and_verified(self):
        with patch.object(agy_desktop, "verify", return_value=True) as mock_verify:
            sent = mcp_call(
                self.server,
                "mail_send",
                meta={},
                caller_session=SID_A,
                to=["codex"],
                msg_type="question",
                subject="Via caller_session",
                body="Need status",
                expects_reply=True,
            )
            mock_verify.assert_called_once_with(SID_A, str(self.ws_a.resolve()))

        qid = sent["id"]
        questions = self._questions()
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["mid"], qid)
        self.assertEqual(questions[0]["sid"], SID_A)
        reply = self.store.send_message("codex", ["agy"], "", "OK 42", reply_to=qid, msg_type="status")
        choice = self.core.route(reply)
        self.assertEqual(choice["session_id"], SID_A)
        self.assertEqual(choice["reason"], "answer")

    def test_meta_takes_precedence_over_caller_session_on_send(self):
        with patch.object(agy_desktop, "verify", return_value=True) as mock_verify:
            sent = mcp_call(
                self.server,
                "mail_send",
                meta={"conversationId": SID_A},
                caller_session=SID_B,
                to=["codex"],
                msg_type="question",
                subject="Precedence",
                body="Who owns me?",
                expects_reply=True,
            )
            mock_verify.assert_called_once_with(SID_A, str(self.ws_a.resolve()))

        reply = self.store.send_message("codex", ["agy"], "", "You do", reply_to=sent["id"])
        self.assertEqual(self.core.owner(reply), SID_A)
        self.assertEqual(self._questions()[0]["sid"], SID_A)

    def test_agy_mail_send_fail_closed_when_unregistered_or_wrong_agent_or_role(self):
        # Register SID_UNREG only under codex (not agy), and SID_ROUTER as agy router.
        Desktop(self.store, "codex").register(SID_UNREG, self.ws_a)
        self.core.register(SID_ROUTER, self.ws_b, role="router")

        for bad_sid in (SID_UNREG, SID_ROUTER, "99999999-9999-4999-8999-999999999999"):
            with self.subTest(bad_sid=bad_sid):
                with patch.object(agy_desktop, "verify", return_value=True) as mock_verify:
                    sent = mcp_call(
                        self.server,
                        "mail_send",
                        caller_session=bad_sid,
                        to=["codex"],
                        msg_type="question",
                        subject="Should not bind",
                        body="Body",
                        expects_reply=True,
                    )
                    mock_verify.assert_not_called()
                self.assertEqual(self.store.read_message(sent["id"])["body"].strip(), "Body")

        self.assertEqual(self.core.status()["bindings"], [])
        self.assertEqual(self._questions(), [])

    def test_agy_mail_send_fail_closed_when_verify_fails_or_raises(self):
        for side_effect in (False, RuntimeError("hub down")):
            with self.subTest(side_effect=side_effect):
                kwargs = {"side_effect": side_effect} if isinstance(side_effect, Exception) else {"return_value": side_effect}
                with patch.object(agy_desktop, "verify", **kwargs) as mock_verify:
                    sent = mcp_call(
                        self.server,
                        "mail_send",
                        caller_session=SID_A,
                        to=["codex"],
                        msg_type="question",
                        subject="Verify fails",
                        body="Still saved",
                        expects_reply=True,
                    )
                    mock_verify.assert_called_once_with(SID_A, str(self.ws_a.resolve()))
                # Mail is still saved and returned cleanly, but no binding or question row is written.
                self.assertEqual(self.store.read_message(sent["id"])["body"].strip(), "Still saved")

        self.assertEqual(self.core.status()["bindings"], [])
        self.assertEqual(self._questions(), [])

    def test_verify_agy_rejects_empty_workspace(self):
        with patch.object(agy_desktop, "verify", return_value=True) as mock_verify:
            self.assertFalse(verify_agy(SID_A, ""))
            self.assertFalse(verify_agy(SID_A, "   "))
            self.assertFalse(verify_agy(SID_A, None))
            mock_verify.assert_not_called()

    def test_invalid_caller_session_type_fails_before_writing(self):
        before = len(list(self.store.messages_dir.glob("*.md")))
        mcp_call(
            self.server,
            "mail_send",
            caller_session=12345,
            to=["codex"],
            subject="Bad type",
            body="Should not write",
            error=True,
        )
        self.assertEqual(len(list(self.store.messages_dir.glob("*.md"))), before)

    def test_agy_mail_read_batch_with_meta_and_caller_session(self):
        m_a1 = self.store.send_message("codex", f"agy#{SID_A}", "T1", "body A1")["id"]
        m_a2 = self.store.send_message("codex", "agy", "T2", "body A2", target_session=SID_A)["id"]
        m_b = self.store.send_message("codex", f"agy#{SID_B}", "T3", "body B")["id"]
        m_plain = self.store.send_message("codex", "agy", "T4", "body plain")["id"]

        # Works via _meta.conversationId
        batch_conv = mcp_call(self.server, "mail_read", msg_ids=[m_a1, m_a2], meta={"conversationId": SID_A})
        self.assertEqual([m["id"] for m in batch_conv["messages"]], [m_a1, m_a2])

        # Works via _meta.threadId
        batch_thr = mcp_call(self.server, "mail_read", msg_ids=[m_a1, m_a2], meta={"threadId": SID_A})
        self.assertEqual([m["id"] for m in batch_thr["messages"]], [m_a1, m_a2])

        # Works via caller_session fallback
        batch_arg = mcp_call(self.server, "mail_read", msg_ids=[m_a1, m_a2], caller_session=SID_A)
        self.assertEqual([m["id"] for m in batch_arg["messages"]], [m_a1, m_a2])

        # Rejects missing or mismatched caller
        mcp_call(self.server, "mail_read", msg_ids=[m_a1], meta={}, error=True)
        mcp_call(self.server, "mail_read", msg_ids=[m_a1], caller_session=SID_B, error=True)
        mcp_call(self.server, "mail_read", msg_ids=[m_a1], meta={"conversationId": SID_B}, error=True)

        # _meta takes precedence over caller_session (even if caller_session matches)
        mcp_call(
            self.server,
            "mail_read",
            msg_ids=[m_a1],
            meta={"conversationId": SID_B},
            caller_session=SID_A,
            error=True,
        )
        mcp_call(
            self.server,
            "mail_read",
            msg_ids=[m_a1],
            meta={"threadId": SID_B},
            caller_session=SID_A,
            error=True,
        )

        # Rejects mixing sessions or mixing targeted + untargeted
        mcp_call(self.server, "mail_read", msg_ids=[m_a1, m_b], caller_session=SID_A, error=True)
        mcp_call(self.server, "mail_read", msg_ids=[m_a1, m_plain], caller_session=SID_A, error=True)

        # Batch read remains strictly read-only
        self.assertFalse(list(self.store.cursors_dir.glob("*.json")))


if __name__ == "__main__":
    unittest.main()
