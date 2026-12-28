from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_MCP_BIN = REPO_ROOT / "bin" / "amail-mcp"

EXPECTED_TOOLS = {
    "mail_init",
    "mail_register",
    "mail_peers",
    "mail_plan_create",
    "mail_plan_list",
    "mail_plan_show",
    "mail_plan_update",
    "mail_send",
    "mail_search",
    "mail_inbox",
    "mail_read",
    "mail_thread",
    "mail_ack",
    "mail_claim_acquire",
    "mail_claim_list",
    "mail_claim_release",
    "mail_sync",
    "mail_session_register",
    "mail_session_list",
    "mail_session_offers",
    "mail_session_accept",
    "mail_session_decline",
    "mail_session_transfer",
}


class MCPTestClient:
    """Real subprocess stdio client for bin/amail-mcp."""

    def __init__(
        self,
        args: Optional[List[str]] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("AGENT_MAIL_")
        }
        if extra_env:
            env.update(extra_env)

        self.proc = subprocess.Popen(
            [sys.executable, str(AMAIL_MCP_BIN), *(args or [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._next_id = 1
        self._closed = False

    def send_raw(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def recv_json(self) -> Dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(
                f"Unexpected EOF from amail-mcp (rc={self.proc.poll()}). stderr={stderr!r}"
            )
        return json.loads(line)

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        payload: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        self.send_raw(json.dumps(payload))
        resp = self.recv_json()
        if resp.get("id") != req_id:
            raise AssertionError(f"Mismatched JSON-RPC id: expected {req_id}, got {resp!r}")
        return resp

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        self.send_raw(json.dumps(payload))

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resp = self.request(
            "tools/call",
            {"name": name, "arguments": arguments if arguments is not None else {}},
        )
        if "error" in resp:
            raise AssertionError(f"Unexpected JSON-RPC error calling tool {name}: {resp}")
        return resp["result"]

    def close(self) -> tuple[int, str]:
        if self._closed:
            return (self.proc.returncode or 0), ""
        self._closed = True
        assert self.proc.stdin is not None
        assert self.proc.stderr is not None
        self.proc.stdin.close()
        stderr = self.proc.stderr.read()
        rc = self.proc.wait(timeout=10)
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        self.proc.stderr.close()
        return rc, stderr


class TestMCPServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mcp_store"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _spawn(
        self,
        args: Optional[List[str]] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> MCPTestClient:
        client = MCPTestClient(args=args, extra_env=extra_env)
        self.addCleanup(self._cleanup_client, client)
        return client

    def _cleanup_client(self, client: MCPTestClient) -> None:
        if not client._closed:
            client.close()

    def test_protocol_handshake_versions_notifications_ping_and_errors(self) -> None:
        # Test 2025-03-26, 2024-11-05, and unknown fallback
        for requested, expected in (
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("2099-01-01", "2024-11-05"),
        ):
            client = self._spawn(["--home", str(self.home), "--node", "macbook"])
            resp = client.request(
                "initialize",
                {
                    "protocolVersion": requested,
                    "capabilities": {},
                    "clientInfo": {"name": "unittest", "version": "1.0"},
                },
            )
            result = resp["result"]
            self.assertEqual(result["protocolVersion"], expected)
            self.assertIn("tools", result["capabilities"])
            self.assertIn("resources", result["capabilities"])
            self.assertEqual(result["serverInfo"]["name"], "agent-mail")
            self.assertTrue(result["serverInfo"]["version"])

            # notifications/initialized must NOT produce a response
            client.notify("notifications/initialized")
            # Immediate ping proves no stray notification reply preceded it
            ping_resp = client.request("ping")
            self.assertEqual(ping_resp["result"], {})

            # Unknown method -> -32601
            unk_resp = client.request("nonexistent/method")
            self.assertEqual(unk_resp["error"]["code"], -32601)

            # Invalid JSON -> -32700 with id=None
            client.send_raw("{this is not valid json")
            parse_err = client.recv_json()
            self.assertIsNone(parse_err["id"])
            self.assertEqual(parse_err["error"]["code"], -32700)

            rc, stderr = client.close()
            self.assertEqual(rc, 0)
            self.assertEqual(stderr, "")

    def test_tools_list_all_16_schemas_and_full_workflow_and_resources(self) -> None:
        client = self._spawn(["--home", str(self.home), "--node", "macbook"])
        client.request("initialize", {"protocolVersion": "2025-03-26"})
        client.notify("notifications/initialized")

        # tools/list verifies all 23 tools and valid JSON schemas
        tools_resp = client.request("tools/list")
        tools = tools_resp["result"]["tools"]
        self.assertEqual(len(tools), 23)
        names = {t["name"] for t in tools}
        self.assertEqual(names, EXPECTED_TOOLS)

        for tool in tools:
            self.assertTrue(tool["description"].strip(), msg=tool["name"])
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object", msg=tool["name"])
            self.assertIsInstance(schema["properties"], dict, msg=tool["name"])
            self.assertIs(schema.get("additionalProperties"), False, msg=tool["name"])
            for req in schema.get("required", []):
                self.assertIn(req, schema["properties"], msg=f"{tool['name']}.{req}")

        # 1. mail_register + mail_peers
        reg_res = client.call_tool(
            "mail_register",
            {
                "agent": "agy",
                "role": "coordinator",
                "capabilities": ["planning", "review"],
                "repos": ["webapp"],
                "note": "Online via MCP",
            },
        )
        self.assertFalse(reg_res["isError"])
        reg_data = json.loads(reg_res["content"][0]["text"])
        self.assertEqual(reg_data["agent_id"], "agy")
        self.assertEqual(reg_data["node"], "macbook")

        peers_res = client.call_tool("mail_peers", {})
        self.assertFalse(peers_res["isError"])
        peers_data = json.loads(peers_res["content"][0]["text"])
        self.assertEqual(len(peers_data), 1)
        self.assertEqual(peers_data[0]["agent_id"], "agy")

        # 2. mail_plan_create / update / show / list
        plan_res = client.call_tool(
            "mail_plan_create",
            {
                "plan_id": "auth-v2",
                "title": "Auth v2 Migration",
                "created_by": "agy",
                "participants": ["cc"],
                "repo": "webapp",
                "branch": "feat/auth-v2",
                "body": "## Goals\n- Rotate JWT keys",
            },
        )
        self.assertFalse(plan_res["isError"])
        plan_data = json.loads(plan_res["content"][0]["text"])
        self.assertEqual(plan_data["id"], "auth-v2")

        upd_res = client.call_tool(
            "mail_plan_update",
            {
                "plan_id": "auth-v2",
                "agent": "cc",
                "note": "Middleware wired up",
                "add_participants": ["codex"],
            },
        )
        self.assertFalse(upd_res["isError"])
        upd_data = json.loads(upd_res["content"][0]["text"])
        self.assertEqual(upd_data["effective_participants"], ["agy", "cc", "codex"])

        plans_list_res = client.call_tool("mail_plan_list", {"status": "active"})
        plans_list = json.loads(plans_list_res["content"][0]["text"])
        self.assertEqual(len(plans_list), 1)
        self.assertEqual(plans_list[0]["id"], "auth-v2")

        # 3. mail_send (proposal + reply), mail_inbox, mail_read, mail_thread, mail_ack
        send_res = client.call_tool(
            "mail_send",
            {
                "from_agent": "agy",
                "to": ["cc", "codex"],
                "msg_type": "plan.propose",
                "plan_id": "auth-v2",
                "subject": "Review auth-v2 design",
                "body": "Please verify token TTL and claims.",
                "priority": "high",
                "expects_reply": True,
            },
        )
        self.assertFalse(send_res["isError"])
        msg1 = json.loads(send_res["content"][0]["text"])

        # Advance past current millisecond so ULID short prefixes are distinct
        time.sleep(0.002)

        reply_res = client.call_tool(
            "mail_send",
            {
                "from_agent": "cc",
                "reply_to": msg1["id"][:12],
                "msg_type": "handoff",
                "body": "Backend done, over to codex.",
            },
        )
        self.assertFalse(reply_res["isError"])
        msg2 = json.loads(reply_res["content"][0]["text"])
        self.assertEqual(msg2["thread_id"], msg1["id"])
        self.assertEqual(msg2["plan_id"], "auth-v2")
        self.assertEqual(msg2["to"], ["agy"])

        # mail_inbox for cc sees msg1 unread
        inbox_cc_res = client.call_tool("mail_inbox", {"agent": "cc", "unread_only": True})
        self.assertFalse(inbox_cc_res["isError"])
        inbox_cc = json.loads(inbox_cc_res["content"][0]["text"])
        self.assertEqual([m["id"] for m in inbox_cc], [msg1["id"]])

        # mail_read leaves the message unread unless mark_read=true (same as the CLI)
        peek_res = client.call_tool("mail_read", {"msg_id": msg1["id"][:12], "agent": "cc"})
        self.assertFalse(peek_res["isError"], msg=f"mail_read error: {peek_res}")
        self.assertFalse(json.loads(peek_res["content"][0]["text"])["is_read"])
        read_cc_res = client.call_tool(
            "mail_read", {"msg_id": msg1["id"][:12], "agent": "cc", "mark_read": True}
        )
        self.assertFalse(read_cc_res["isError"], msg=f"mail_read error: {read_cc_res}")
        read_cc = json.loads(read_cc_res["content"][0]["text"])
        self.assertTrue(read_cc["is_read"])
        self.assertFalse(read_cc["is_acked"])

        # mail_thread returns both messages in chronological order
        thread_res = client.call_tool("mail_thread", {"thread_id": msg1["id"][:12], "agent": "cc"})
        self.assertFalse(thread_res["isError"])
        thread_data = json.loads(thread_res["content"][0]["text"])
        self.assertEqual(thread_data["count"], 2)
        self.assertEqual([m["id"] for m in thread_data["messages"]], [msg1["id"], msg2["id"]])

        # mail_ack acknowledges msg1 for codex (explicit force because codex has not replied)
        ack_res = client.call_tool(
            "mail_ack",
            {
                "agent": "codex",
                "msg_ids": [msg1["id"][:12]],
                "ack": True,
                "force": True,
                "reason": "test fixture",
            },
        )
        self.assertFalse(ack_res["isError"])
        ack_data = json.loads(ack_res["content"][0]["text"])
        self.assertEqual(ack_data["updated_ids"], [msg1["id"]])
        self.assertTrue(ack_data["ack"])

        # 4. mail_claim_acquire (including isError: true conflict), mail_claim_list, mail_claim_release
        c1_res = client.call_tool(
            "mail_claim_acquire",
            {
                "agent": "cc",
                "repo": "webapp",
                "paths": ["src/auth/**"],
                "plan_id": "auth-v2",
                "ttl": "45m",
                "note": "Editing auth module",
            },
        )
        self.assertFalse(c1_res["isError"])
        c1 = json.loads(c1_res["content"][0]["text"])
        self.assertTrue(c1["is_active"])

        # Conflicting acquire returns isError: true with conflict payload
        conflict_res = client.call_tool(
            "mail_claim_acquire",
            {
                "agent": "codex",
                "repo": "webapp",
                "paths": ["src/auth/login.py"],
            },
        )
        self.assertTrue(conflict_res["isError"])
        conflict_data = json.loads(conflict_res["content"][0]["text"])
        self.assertEqual(conflict_data["error"], "claim_conflict")
        self.assertEqual(conflict_data["conflicts"][0]["id"], c1["id"])

        claims_list = json.loads(
            client.call_tool("mail_claim_list", {"repo": "webapp"})["content"][0]["text"]
        )
        self.assertEqual([c["id"] for c in claims_list], [c1["id"]])

        plan_show = json.loads(
            client.call_tool("mail_plan_show", {"plan_id": "auth-v2"})["content"][0]["text"]
        )
        self.assertEqual(len(plan_show["active_claims"]), 1)
        self.assertEqual(len(plan_show["recent_messages"]), 2)

        # 5. Resources: list, templates/list, read (static + templates + missing -32002)
        res_list = client.request("resources/list")["result"]["resources"]
        self.assertEqual(
            {r["uri"] for r in res_list},
            {"agent-mail://peers", "agent-mail://plans", "agent-mail://claims"},
        )

        tpl_list = client.request("resources/templates/list")["result"]["resourceTemplates"]
        self.assertEqual(
            {t["uriTemplate"] for t in tpl_list},
            {"agent-mail://plan/{plan_id}", "agent-mail://message/{msg_id}"},
        )

        r_peers = json.loads(
            client.request("resources/read", {"uri": "agent-mail://peers"})["result"][
                "contents"
            ][0]["text"]
        )
        self.assertEqual(len(r_peers), 1)

        r_plans = json.loads(
            client.request("resources/read", {"uri": "agent-mail://plans"})["result"][
                "contents"
            ][0]["text"]
        )
        self.assertEqual([p["id"] for p in r_plans], ["auth-v2"])

        r_claims = json.loads(
            client.request("resources/read", {"uri": "agent-mail://claims"})["result"][
                "contents"
            ][0]["text"]
        )
        self.assertEqual([c["id"] for c in r_claims], [c1["id"]])

        r_plan = json.loads(
            client.request("resources/read", {"uri": "agent-mail://plan/auth-v2"})[
                "result"
            ]["contents"][0]["text"]
        )
        self.assertEqual(r_plan["id"], "auth-v2")
        self.assertEqual(len(r_plan["updates"]), 1)

        r_msg = json.loads(
            client.request("resources/read", {"uri": f"agent-mail://message/{msg1['id']}"})[
                "result"
            ]["contents"][0]["text"]
        )
        self.assertEqual(r_msg["id"], msg1["id"])
        self.assertEqual(r_msg["subject"], "Review auth-v2 design")

        # Missing resources -> JSON-RPC -32002
        for missing_uri in (
            "agent-mail://plan/does-not-exist",
            "agent-mail://message/01ZZZZZZZZZZZZZZZZZZZZZZZZ",
            "agent-mail://unknown",
        ):
            err_resp = client.request("resources/read", {"uri": missing_uri})
            self.assertEqual(
                err_resp["error"]["code"], -32002, msg=f"Expected -32002 for {missing_uri}"
            )

        # Release claim via mail_claim_release
        rel_res = client.call_tool(
            "mail_claim_release",
            {"agent": "cc", "claim_id": c1["id"][:12]},
        )
        self.assertFalse(rel_res["isError"])
        rel_data = json.loads(rel_res["content"][0]["text"])
        self.assertEqual(rel_data["status"], "released")

        rc, stderr = client.close()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")

    def test_agent_mail_agent_env_default_fallback(self) -> None:
        client = self._spawn(
            args=[],
            extra_env={
                "AGENT_MAIL_HOME": str(self.home),
                "AGENT_MAIL_NODE": "linux-box",
                "AGENT_MAIL_AGENT": "codex",
            },
        )
        client.request("initialize", {"protocolVersion": "2024-11-05"})
        client.notify("notifications/initialized")

        # Register without passing 'agent' -> falls back to AGENT_MAIL_AGENT='codex'
        reg = json.loads(
            client.call_tool("mail_register", {"role": "tester"})["content"][0]["text"]
        )
        self.assertEqual(reg["agent_id"], "codex")
        self.assertEqual(reg["node"], "linux-box")

        # Create plan without passing 'created_by'
        plan = json.loads(
            client.call_tool(
                "mail_plan_create",
                {"plan_id": "qa-suite", "title": "QA Suite"},
            )["content"][0]["text"]
        )
        self.assertEqual(plan["created_by"], "codex")

        # Send message to self without passing 'from_agent'
        msg = json.loads(
            client.call_tool(
                "mail_send",
                {
                    "to": ["codex"],
                    "subject": "Self check",
                    "body": "Testing env default agent.",
                },
            )["content"][0]["text"]
        )
        self.assertEqual(msg["from"], "codex")

        # Inbox without passing 'agent' sees self-addressed unread message
        inbox = json.loads(
            client.call_tool("mail_inbox", {})["content"][0]["text"]
        )
        self.assertEqual([m["id"] for m in inbox], [msg["id"]])

        # Resource read of message must NOT mark it read
        r_msg = json.loads(
            client.request("resources/read", {"uri": f"agent-mail://message/{msg['id']}"})[
                "result"
            ]["contents"][0]["text"]
        )
        self.assertFalse(r_msg["is_read"])

        # mail_ack without passing 'agent'
        ack = json.loads(
            client.call_tool("mail_ack", {"msg_ids": [msg["id"]]})["content"][0]["text"]
        )
        self.assertEqual(ack["agent_id"], "codex")

        # Claim acquire & release without passing 'agent'
        claim = json.loads(
            client.call_tool(
                "mail_claim_acquire",
                {"repo": "webapp", "paths": ["tests/**"]},
            )["content"][0]["text"]
        )
        self.assertEqual(claim["agent_id"], "codex")

        released = json.loads(
            client.call_tool("mail_claim_release", {"claim_id": claim["id"]})[
                "content"
            ][0]["text"]
        )
        self.assertEqual(released["released_by"], "codex")

        rc, stderr = client.close()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
