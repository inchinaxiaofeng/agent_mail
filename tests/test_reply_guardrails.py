from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"
SKILL_MD = REPO_ROOT / "skills" / "agent-mail" / "SKILL.md"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.models import Message, REPLY_REQUIRED_TYPES
from agent_mail.store import (
    MailStore,
    ValidationError,
    _build_reply_lookup,
    message_requires_reply,
)
from agent_mail.watch import build_trigger_prompt
from agent_mail.web import create_server

try:
    from tests.test_mcp_server import MCPTestClient
except ImportError:
    from test_mcp_server import MCPTestClient


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_MAIL_")}
    if extra:
        env.update(extra)
    return env


def _run_amail(
    home: Path,
    args: List[str],
    *,
    node: str = "macbook",
    stdin_text: Optional[str] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(AMAIL_BIN), "--home", str(home), "--node", node, *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=_clean_env(),
    )


class TestMessageRequiresReplyAndLookup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="macbook")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_reply_required_types_constant(self) -> None:
        self.assertEqual(REPLY_REQUIRED_TYPES, ("question", "review.request", "blocker"))

    def test_message_requires_reply_matrix(self) -> None:
        def _msg(
            *,
            from_agent: str = "codex",
            to: Optional[List[str]] = None,
            cc: Optional[List[str]] = None,
            msg_type: str = "note",
            expects_reply: bool = False,
        ) -> Message:
            return Message(
                id="01TEST00000000000000000001",
                type=msg_type,
                from_agent=from_agent,
                to=to if to is not None else ["agy"],
                cc=cc or [],
                subject="test",
                body="body",
                created_at="2026-01-01T00:00:00.000Z",
                node="macbook",
                thread_id="01TEST00000000000000000001",
                expects_reply=expects_reply,
            )

        # Self-sent never requires reply even if question + expects_reply
        self.assertFalse(
            message_requires_reply(
                _msg(from_agent="agy", to=["agy"], msg_type="question", expects_reply=True),
                "agy",
            )
        )

        # Direct to with REPLY_REQUIRED_TYPES -> True even when expects_reply=False
        for rtype in ("question", "review.request", "blocker"):
            self.assertTrue(
                message_requires_reply(_msg(to=["agy"], msg_type=rtype, expects_reply=False), "agy"),
                msg=f"Expected {rtype} to require reply",
            )

        # Direct to with handoff + expects_reply=False -> False; expects_reply=True -> True
        self.assertFalse(
            message_requires_reply(_msg(to=["agy"], msg_type="handoff", expects_reply=False), "agy")
        )
        self.assertTrue(
            message_requires_reply(_msg(to=["agy"], msg_type="handoff", expects_reply=True), "agy")
        )

        # Session-addressed recipient agy#<session> matches agy
        self.assertTrue(
            message_requires_reply(
                _msg(to=["agy#ppa-sess"], msg_type="question", expects_reply=False), "agy"
            )
        )
        self.assertTrue(
            message_requires_reply(
                _msg(to=["agy#ppa-sess"], msg_type="handoff", expects_reply=True), "agy"
            )
        )
        self.assertFalse(
            message_requires_reply(
                _msg(to=["agy#ppa-sess"], msg_type="handoff", expects_reply=False), "agy"
            )
        )

        # Broadcast all / * only requires reply when expects_reply=True
        for bcast in ("all", "*"):
            self.assertFalse(
                message_requires_reply(
                    _msg(to=[bcast], msg_type="question", expects_reply=False), "agy"
                )
            )
            self.assertTrue(
                message_requires_reply(
                    _msg(to=[bcast], msg_type="note", expects_reply=True), "agy"
                )
            )

        # CC-only never requires reply
        self.assertFalse(
            message_requires_reply(
                _msg(to=["cc"], cc=["agy"], msg_type="question", expects_reply=True), "agy"
            )
        )
        self.assertFalse(
            message_requires_reply(
                _msg(to=["cc"], cc=["agy#sess"], msg_type="blocker", expects_reply=True), "agy"
            )
        )

    def test_is_replied_direct_and_merged_thread_followup(self) -> None:
        m1 = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Question 1",
            body="First question",
        )
        time.sleep(0.002)
        m2 = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            thread_id=m1["thread_id"],
            msg_type="question",
            subject="Question 1 follow-up",
            body="Second question in same thread",
        )
        # Before reply, both need reply
        r1_before = self.store.read_message(m1["id"], agent_id="agy")
        r2_before = self.store.read_message(m2["id"], agent_id="agy")
        self.assertFalse(r1_before["is_replied"])
        self.assertTrue(r1_before["needs_reply"])
        self.assertFalse(r2_before["is_replied"])
        self.assertTrue(r2_before["needs_reply"])

        time.sleep(0.002)
        # Single merged reply from agy replying to m2 covers both m2 (direct) and m1 (same thread, later)
        self.store.send_message(
            from_agent="agy",
            to=None,
            reply_to=m2["id"],
            msg_type="status",
            subject="",
            body="Answered both questions here.",
        )
        r1_after = self.store.read_message(m1["id"], agent_id="agy")
        r2_after = self.store.read_message(m2["id"], agent_id="agy")
        self.assertTrue(r1_after["is_replied"])
        self.assertFalse(r1_after["needs_reply"])
        self.assertTrue(r2_after["is_replied"])
        self.assertFalse(r2_after["needs_reply"])

        time.sleep(0.002)
        # A subsequent question from codex in the same thread AFTER agy's reply needs a fresh reply
        m4 = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            thread_id=m1["thread_id"],
            msg_type="question",
            subject="New follow-up",
            body="One more thing",
        )
        r4 = self.store.read_message(m4["id"], agent_id="agy")
        self.assertFalse(r4["is_replied"])
        self.assertTrue(r4["needs_reply"])

    def test_reply_lookup_non_ulid_fallback_to_created_at(self) -> None:
        older = Message(
            id="msg-z-older",
            type="question",
            from_agent="codex",
            to=["agy"],
            subject="Old",
            body="?",
            created_at="2026-01-01T00:00:01.000Z",
            node="n1",
            thread_id="thread-custom",
        )
        newer_reply = Message(
            id="msg-a-newer",
            type="status",
            from_agent="agy",
            to=["codex"],
            subject="Re: Old",
            body="!",
            created_at="2026-01-01T00:00:02.000Z",
            node="n1",
            thread_id="thread-custom",
        )
        lookup = _build_reply_lookup([older, newer_reply])
        self.assertTrue(lookup.is_replied(older, "agy"))


class TestAckGuardrailsAndOneStepReply(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="macbook")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_mark_messages_blocks_unreplied_and_allows_non_reply_or_force(self) -> None:
        q = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Need answer",
            body="What is X?",
        )
        rr = self.store.send_message(
            from_agent="codex",
            to=["agy#dev"],
            msg_type="review.request",
            subject="Review PR",
            body="Please review.",
        )
        blk = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="blocker",
            subject="Blocked",
            body="CI broken.",
        )
        exp = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="handoff",
            expects_reply=True,
            subject="Confirm handoff",
            body="Please confirm.",
        )
        handoff_no_reply = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="handoff",
            expects_reply=False,
            subject="FYI handoff",
            body="All yours.",
        )
        cc_only = self.store.send_message(
            from_agent="codex",
            to=["cc"],
            cc=["agy"],
            msg_type="question",
            expects_reply=True,
            subject="CC question",
            body="FYI only for agy.",
        )

        # Allowed without reply: handoff (expects_reply=False) and CC-only
        # First verify batch atomicity: mixing a valid msg with an unreplied question fails without partial cursor write
        with self.assertRaises(ValidationError):
            self.store.mark_messages("agy", [handoff_no_reply["id"], q["id"]], ack=True)
        self.assertFalse(self.store.read_message(handoff_no_reply["id"], agent_id="agy")["is_acked"])

        ok_res = self.store.mark_messages("agy", [handoff_no_reply["id"], cc_only["id"]], ack=True)
        self.assertTrue(ok_res["ack"])

        # Blocked without reply: question, review.request (agy#dev), blocker, expects_reply=True
        for msg, expected_reason in (
            (q, "type=question"),
            (rr, "type=review.request"),
            (blk, "type=blocker"),
            (exp, "expects_reply=true"),
        ):
            with self.assertRaises(ValidationError) as ctx:
                self.store.mark_messages("agy", [msg["id"]], ack=True)
            err = str(ctx.exception)
            self.assertIn(msg["id"], err)
            self.assertIn(expected_reason, err)
            self.assertIn("amail reply", err)
            self.assertIn("ack_reply_to=true", err)
            self.assertIn("--force", err)

        # read_message(ack=True) also blocks unreplied and allows with force=True
        with self.assertRaises(ValidationError):
            self.store.read_message(q["id"], agent_id="agy", ack=True)
        forced_read = self.store.read_message(
            q["id"], agent_id="agy", ack=True, force=True, reason="discussed in person"
        )
        self.assertTrue(forced_read["is_acked"])
        self.assertTrue(forced_read["needs_reply"])

        # mark_messages(ack=True, force=True, reason=...) succeeds
        forced_ack = self.store.mark_messages(
            "agy", [blk["id"]], ack=True, force=True, reason="duplicate blocker"
        )
        self.assertTrue(forced_ack["ack"])
        self.assertTrue(forced_ack["forced"])
        self.assertEqual(forced_ack["reason"], "duplicate blocker")

    def test_cli_ack_read_and_reply_ack_one_step(self) -> None:
        q = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="CLI guardrail test",
            body="Please confirm.",
        )

        # amail ack blocked without reply
        p_ack_fail = _run_amail(self.home, ["ack", q["id"], "--as", "agy"])
        self.assertNotEqual(p_ack_fail.returncode, 0)
        self.assertIn(q["id"], p_ack_fail.stderr)
        self.assertIn("type=question", p_ack_fail.stderr)

        # amail read --ack blocked without reply
        p_read_fail = _run_amail(self.home, ["read", q["id"], "--as", "agy", "--ack"])
        self.assertNotEqual(p_read_fail.returncode, 0)
        self.assertIn(q["id"], p_read_fail.stderr)

        # amail reply --ack sends reply and acks parent in one step
        p_reply = _run_amail(
            self.home,
            [
                "reply",
                q["id"][:12],
                "--from",
                "agy",
                "--type",
                "status",
                "--body",
                "Confirmed!",
                "--ack",
                "--json",
            ],
        )
        self.assertEqual(p_reply.returncode, 0, msg=p_reply.stderr)
        receipt = json.loads(p_reply.stdout)
        self.assertEqual(receipt["acked_reply_to"], q["id"])
        self.assertNotIn("body", receipt)

        parent_after = self.store.read_message(q["id"], agent_id="agy")
        self.assertTrue(parent_after["is_read"])
        self.assertTrue(parent_after["is_acked"])
        self.assertTrue(parent_after["is_replied"])
        self.assertFalse(parent_after["needs_reply"])

        # CLI --force --reason on another unreplied question
        q2 = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Force ack CLI test",
            body="Second question.",
        )
        p_force = _run_amail(
            self.home,
            [
                "ack",
                q2["id"],
                "--as",
                "agy",
                "--force",
                "--reason",
                "resolved out of band",
                "--json",
            ],
        )
        self.assertEqual(p_force.returncode, 0, msg=p_force.stderr)
        force_data = json.loads(p_force.stdout)
        self.assertTrue(force_data["ack"])
        self.assertTrue(force_data["forced"])
        self.assertEqual(force_data["reason"], "resolved out of band")

    def test_mcp_guardrails_and_ack_reply_to_one_step(self) -> None:
        q = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="MCP guardrail",
            body="Answer via MCP.",
        )
        q_force = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="blocker",
            subject="MCP force ack",
            body="Can be force acked.",
        )

        client = MCPTestClient(["--home", str(self.home), "--node", "macbook", "--agent", "agy"])
        self.addCleanup(client.close)
        client.request("initialize", {"protocolVersion": "2025-03-26"})
        client.notify("notifications/initialized")

        # mail_ack blocked on unreplied question
        ack_err = client.call_tool("mail_ack", {"msg_ids": [q["id"]]})
        self.assertTrue(ack_err["isError"])
        err_payload = json.loads(ack_err["content"][0]["text"])
        self.assertEqual(err_payload["error"], "ValidationError")
        self.assertIn(q["id"], err_payload["message"])

        # mail_read(ack=True) blocked on unreplied question
        read_err = client.call_tool("mail_read", {"msg_id": q["id"], "ack": True})
        self.assertTrue(read_err["isError"])

        # mail_send(reply_to=..., ack_reply_to=True) succeeds in one step
        send_ok = client.call_tool(
            "mail_send",
            {
                "reply_to": q["id"],
                "msg_type": "status",
                "body": "Handled via MCP.",
                "ack_reply_to": True,
            },
        )
        self.assertFalse(send_ok["isError"], msg=send_ok)
        receipt = json.loads(send_ok["content"][0]["text"])
        self.assertEqual(receipt["acked_reply_to"], q["id"])
        self.assertNotIn("body", receipt)

        parent = self.store.read_message(q["id"], agent_id="agy")
        self.assertTrue(parent["is_acked"])
        self.assertTrue(parent["is_replied"])
        self.assertFalse(parent["needs_reply"])

        # mail_ack with force=True, reason=... bypasses guardrail
        force_ok = client.call_tool(
            "mail_ack",
            {"msg_ids": [q_force["id"]], "force": True, "reason": "handled elsewhere"},
        )
        self.assertFalse(force_ok["isError"], msg=force_ok)
        force_data = json.loads(force_ok["content"][0]["text"])
        self.assertTrue(force_data["ack"])
        self.assertTrue(force_data["forced"])


class TestBodyValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="macbook")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_dash_body_and_empty_reply_rejected(self) -> None:
        # Store level rejects literal "-"
        with self.assertRaises(ValidationError) as ctx:
            self.store.send_message(
                from_agent="agy",
                to=["codex"],
                subject="Bad body",
                body="-",
            )
        self.assertIn("--body-file -", str(ctx.exception))

        # CLI send --body - rejected
        p_send_dash = _run_amail(
            self.home,
            ["send", "--from", "agy", "--to", "codex", "--subject", "Bad", "--body", "-"],
        )
        self.assertNotEqual(p_send_dash.returncode, 0)
        self.assertIn("--body-file -", p_send_dash.stderr)

        m = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Please reply",
            body="Real question.",
        )

        # CLI reply --body - rejected
        p_reply_dash = _run_amail(
            self.home,
            ["reply", m["id"], "--from", "agy", "--body", "-"],
        )
        self.assertNotEqual(p_reply_dash.returncode, 0)
        self.assertIn("--body-file -", p_reply_dash.stderr)

        # CLI reply with empty/whitespace body rejected
        p_reply_empty = _run_amail(
            self.home,
            ["reply", m["id"], "--from", "agy"],
        )
        self.assertNotEqual(p_reply_empty.returncode, 0)
        self.assertIn("--body", p_reply_empty.stderr)

        p_reply_ws = _run_amail(
            self.home,
            ["reply", m["id"], "--from", "agy", "--body", "   \n  "],
        )
        self.assertNotEqual(p_reply_ws.returncode, 0)

        # CLI reply --body-file - with real stdin succeeds
        p_stdin = _run_amail(
            self.home,
            ["reply", m["id"], "--from", "agy", "--body-file", "-", "--ack", "--json"],
            stdin_text="Answer piped via stdin.\n",
        )
        self.assertEqual(p_stdin.returncode, 0, msg=p_stdin.stderr)
        data = json.loads(p_stdin.stdout)
        self.assertEqual(data["acked_reply_to"], m["id"])


class TestInboxFiltersAndMCPInbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="macbook")
        self.store.init()

        # 1. Unread non-reply note
        self.m_unread_note = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="note",
            subject="Unread note",
            body="Just FYI.",
        )
        time.sleep(0.002)
        # 2. Read-but-unacked, unreplied question
        self.m_read_unreplied = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Read but unreplied",
            body="Please answer.",
        )
        self.store.mark_messages("agy", [self.m_read_unreplied["id"]], read=True, ack=False)
        time.sleep(0.002)
        # 3. Force-acked but STILL unreplied question (reply debt)
        self.m_force_acked_unreplied = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Force-acked unreplied",
            body="Still owes reply.",
        )
        self.store.mark_messages(
            "agy", [self.m_force_acked_unreplied["id"]], ack=True, force=True, reason="temp"
        )
        time.sleep(0.002)
        # 4. Replied & acked question
        self.m_replied_acked = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            msg_type="question",
            subject="Already replied",
            body="Done question.",
        )
        time.sleep(0.002)
        self.store.send_message(
            from_agent="agy",
            to=None,
            reply_to=self.m_replied_acked["id"],
            msg_type="status",
            subject="",
            body="Answered.",
            ack_reply_to=True,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_cli_inbox_unacked_unreplied_and_text_tags(self) -> None:
        # --unacked includes unread note + read-but-unacked question, excludes acked/force-acked
        p_unacked = _run_amail(self.home, ["inbox", "--as", "agy", "--unacked", "--json"])
        self.assertEqual(p_unacked.returncode, 0, msg=p_unacked.stderr)
        unacked_ids = {m["id"] for m in json.loads(p_unacked.stdout)}
        self.assertEqual(unacked_ids, {self.m_unread_note["id"], self.m_read_unreplied["id"]})

        # --unreplied includes BOTH read-but-unacked AND force-acked unreplied questions
        p_unreplied = _run_amail(self.home, ["inbox", "--as", "agy", "--unreplied", "--json"])
        self.assertEqual(p_unreplied.returncode, 0, msg=p_unreplied.stderr)
        unreplied_ids = {m["id"] for m in json.loads(p_unreplied.stdout)}
        self.assertEqual(
            unreplied_ids,
            {self.m_read_unreplied["id"], self.m_force_acked_unreplied["id"]},
        )

        # Compact text mode displays [NEEDS_REPLY] and [replied], never legacy [reply?]
        p_text = _run_amail(self.home, ["inbox", "--as", "agy"])
        self.assertEqual(p_text.returncode, 0, msg=p_text.stderr)
        self.assertIn("[NEEDS_REPLY]", p_text.stdout)
        self.assertIn("[replied]", p_text.stdout)
        self.assertNotIn("[reply?]", p_text.stdout)

    def test_mcp_inbox_defaults_and_filters(self) -> None:
        client = MCPTestClient(["--home", str(self.home), "--node", "macbook", "--agent", "agy"])
        self.addCleanup(client.close)
        client.request("initialize", {"protocolVersion": "2025-03-26"})
        client.notify("notifications/initialized")

        # Default mail_inbox (no filter args): unacked_only=True -> does NOT hide read-but-unreplied
        default_items = json.loads(client.call_tool("mail_inbox", {})["content"][0]["text"])
        self.assertEqual(
            {m["id"] for m in default_items},
            {self.m_unread_note["id"], self.m_read_unreplied["id"]},
        )

        # Explicit unreplied_only=True (without unread_only) returns read + force-acked reply debt
        unreplied_items = json.loads(
            client.call_tool("mail_inbox", {"unreplied_only": True})["content"][0]["text"]
        )
        self.assertEqual(
            {m["id"] for m in unreplied_items},
            {self.m_read_unreplied["id"], self.m_force_acked_unreplied["id"]},
        )

        # Explicit unacked_only=True (without unread_only) keeps read-but-unacked visible
        unacked_items = json.loads(
            client.call_tool("mail_inbox", {"unacked_only": True})["content"][0]["text"]
        )
        self.assertEqual(
            {m["id"] for m in unacked_items},
            {self.m_unread_note["id"], self.m_read_unreplied["id"]},
        )

        # Explicit unread_only=True shows only unread
        unread_items = json.loads(
            client.call_tool("mail_inbox", {"unread_only": True})["content"][0]["text"]
        )
        self.assertEqual([m["id"] for m in unread_items], [self.m_unread_note["id"]])


class TestWebSessionAddressingAndReplyFlags(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "web_store"
        self.server = create_server(
            home=self.home, host="127.0.0.1", port=0, node="test-node", default_agent="agy", quiet=True
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[0], self.server.server_address[1]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmpdir.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        full_path = f"{path}?{urlencode(params)}" if params else path
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = Request(f"{self.base_url}{full_path}", data=body, headers=headers, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def test_web_recognizes_session_addressing_and_exposes_reply_flags(self) -> None:
        store = MailStore(home=self.home, node="test-node")
        q = store.send_message(
            from_agent="codex",
            to=["agy#ppa-session"],
            msg_type="question",
            subject="Session-targeted question",
            body="Are you tracking agy#ppa-session?",
        )
        self_msg = store.send_message(
            from_agent="agy",
            to=["agy#ppa-session"],
            msg_type="note",
            subject="Self reminder to session",
            body="Remember me.",
        )

        # Overview counts both in unread and attention for agy
        status, ov = self._req("GET", "/api/overview", params={"agent": "agy"})
        self.assertEqual(status, 200)
        self.assertEqual(ov["counts"]["unread"], 2)
        self.assertEqual(ov["counts"]["attention"], 2)

        # Inbox view includes session-addressed messages with is_replied / needs_reply
        status, inbox = self._req("GET", "/api/messages", params={"agent": "agy", "view": "inbox"})
        self.assertEqual(status, 200)
        by_id = {m["id"]: m for m in inbox["messages"]}
        self.assertEqual(set(by_id.keys()), {q["id"], self_msg["id"]})
        self.assertFalse(by_id[q["id"]]["is_replied"])
        self.assertTrue(by_id[q["id"]]["needs_reply"])
        self.assertFalse(by_id[self_msg["id"]]["needs_reply"])

        # Attention view includes q
        status, att = self._req("GET", "/api/messages", params={"agent": "agy", "view": "attention"})
        self.assertEqual(status, 200)
        self.assertIn(q["id"], {m["id"] for m in att["messages"]})

        # Ack without reply -> 400 validation_error
        status, ack_err = self._req(
            "POST",
            "/api/messages/state",
            payload={"agent": "agy", "msg_ids": [q["id"]], "ack": True},
        )
        self.assertEqual(status, 400)
        self.assertEqual(ack_err["code"], "validation_error")

        # Reply via Web API with ack_reply_to=True -> clears needs_reply and marks acked
        status, rep = self._req(
            "POST",
            "/api/messages",
            payload={
                "from_agent": "agy",
                "reply_to": q["id"],
                "msg_type": "status",
                "body": "Yes, tracked!",
                "ack_reply_to": True,
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(rep["message"]["acked_reply_to"], q["id"])

        status, inbox_after = self._req(
            "GET", "/api/messages", params={"agent": "agy", "view": "inbox"}
        )
        self.assertEqual(status, 200)
        q_after = next(m for m in inbox_after["messages"] if m["id"] == q["id"])
        self.assertTrue(q_after["is_replied"])
        self.assertFalse(q_after["needs_reply"])
        self.assertTrue(q_after["is_acked"])


class TestWatchPromptOrderAndSkillDoc(unittest.TestCase):
    def test_watch_prompt_places_reply_before_ack_and_sync_last(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(home=Path(tmp) / "store", node="macbook")
            store.init()
            msg = store.send_message(
                from_agent="codex",
                to=["agy"],
                msg_type="question",
                subject="Order test",
                body="Reply before ack.",
            )
            prompt = build_trigger_prompt(msg=msg, agent_id="agy", store_home=store.home)

        self.assertIn("4. **Reply & Acknowledge (Anti-Loop)**", prompt)
        self.assertIn("ack_reply_to=true", prompt)
        self.assertIn(f"amail reply {msg['id']} --from agy --ack", prompt)
        reply_pos = prompt.index("First **Reply**")
        ack_pos = prompt.index("**Acknowledge**")
        sync_pos = prompt.index("mail_sync")
        self.assertLess(reply_pos, ack_pos)
        self.assertLess(ack_pos, sync_pos)

    def test_skill_doc_uses_unacked_unreplied_and_reply_before_ack(self) -> None:
        content = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("--unacked", content)
        self.assertIn("--unreplied", content)
        self.assertIn("ack_reply_to=true", content)
        self.assertIn("--ack", content)
        self.assertIn("chat bubble", content)


if __name__ == "__main__":
    unittest.main()
