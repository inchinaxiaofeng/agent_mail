from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"
AMAIL_MCP_BIN = REPO_ROOT / "bin" / "amail-mcp"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail import MailRouter, MailStore, parse_recipient_address
from agent_mail.models import Message
from agent_mail.monitor import mark_owned
from agent_mail.store import NotFoundError, ValidationError
from agent_mail.watch import MailWatcher, WATCH_AGENT_ID, default_watch_config


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("AGENT_MAIL_")
        and not k.startswith("AMAIL_")
        and not k.startswith("ANTIGRAVITY_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _create_mock_adapter(
    directory: Path,
    name: str,
    adapter_kind: str,
    record_file: Path,
    session_id: str,
    exit_code: int = 0,
) -> Path:
    """Create a temporary executable Python script simulating an agent CLI."""
    script_path = directory / f"mock_{name}.py"
    payload = {
        "record_file": str(record_file),
        "adapter_kind": adapter_kind,
        "session_id": session_id,
        "exit_code": exit_code,
    }
    body = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"CFG = {json.dumps(payload)}\n"
        "entry = {\n"
        "    'argv': sys.argv[1:],\n"
        "    'cwd': os.getcwd(),\n"
        "    'prompt': os.environ.get('AMAIL_PROMPT', ''),\n"
        "    'env': {\n"
        "        'AGENT_MAIL_HOME': os.environ.get('AGENT_MAIL_HOME', ''),\n"
        "        'AGENT_MAIL_AGENT': os.environ.get('AGENT_MAIL_AGENT', ''),\n"
        "        'AMAIL_MSG_ID': os.environ.get('AMAIL_MSG_ID', ''),\n"
        "        'AMAIL_THREAD_ID': os.environ.get('AMAIL_THREAD_ID', ''),\n"
        "        'AMAIL_PLAN_ID': os.environ.get('AMAIL_PLAN_ID', ''),\n"
        "        'AMAIL_SESSION_ID': os.environ.get('AMAIL_SESSION_ID', ''),\n"
        "        'AMAIL_WORKSPACE': os.environ.get('AMAIL_WORKSPACE', ''),\n"
        "    },\n"
        "}\n"
        "with open(CFG['record_file'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(entry) + '\\n')\n"
        "kind = CFG['adapter_kind']\n"
        "sid = CFG['session_id']\n"
        "if kind == 'claude':\n"
        "    print(json.dumps({'type': 'result', 'session_id': sid, 'result': 'ok'}))\n"
        "elif kind == 'codex':\n"
        "    print(json.dumps({'type': 'thread.started', 'thread_id': sid}))\n"
        "    print(json.dumps({'type': 'turn.completed', 'status': 'ok'}))\n"
        "elif kind == 'agy':\n"
        "    print(json.dumps({'conversation_id': sid, 'status': 'done'}))\n"
        "else:\n"
        "    print(json.dumps({'session_id': sid, 'ok': True}))\n"
        "sys.exit(int(CFG['exit_code']))\n"
    )
    script_path.write_text(body, encoding="utf-8")
    mode = script_path.stat().st_mode
    script_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def _read_invocations(record_file: Path) -> List[Dict[str, Any]]:
    if not record_file.exists():
        return []
    lines = [
        ln.strip()
        for ln in record_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    return [json.loads(ln) for ln in lines]


class _MCPStdioClient:
    """Minimal real subprocess stdio JSON-RPC client for bin/amail-mcp."""

    def __init__(self, args: Optional[List[str]] = None) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(AMAIL_MCP_BIN), *(args or [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=_clean_env(),
        )
        self._next_id = 1
        self._closed = False

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(
                f"Unexpected EOF from amail-mcp (rc={self.proc.poll()}). stderr={stderr!r}"
            )
        resp = json.loads(line)
        if resp.get("id") != req_id:
            raise AssertionError(f"Mismatched JSON-RPC id: expected {req_id}, got {resp!r}")
        return resp

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        assert self.proc.stdin is not None
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resp = self.request(
            "tools/call",
            {"name": name, "arguments": arguments if arguments is not None else {}},
        )
        if "error" in resp:
            raise AssertionError(f"Unexpected JSON-RPC error calling {name}: {resp}")
        return resp["result"]

    def close(self) -> Tuple[int, str]:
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


class TestAddressing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="node-a")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_parse_recipient_address_variants(self) -> None:
        self.assertEqual(parse_recipient_address("agy"), ("agy", None))
        self.assertEqual(parse_recipient_address("agy#ppa"), ("agy", "ppa"))
        self.assertEqual(parse_recipient_address(" agy # sess-01 "), ("agy", "sess-01"))
        self.assertEqual(parse_recipient_address("agy#"), ("agy", None))
        self.assertEqual(parse_recipient_address("cc#worker#extra"), ("cc", "worker#extra"))
        self.assertEqual(parse_recipient_address(""), ("", None))

    def test_agent_hash_session_delivery_and_preservation(self) -> None:
        sent = self.store.send_message(
            from_agent="cc",
            to=["agy#ppa"],
            cc=["codex#review-1"],
            subject="Session addressed task",
            body="Route to ppa session please.",
            msg_type="handoff",
            expects_reply=True,
        )
        self.assertEqual(sent["to"], ["agy#ppa"])
        self.assertEqual(sent["cc"], ["codex#review-1"])

        agy_inbox = self.store.list_inbox("agy", unread_only=True)
        self.assertEqual(len(agy_inbox), 1)
        self.assertEqual(agy_inbox[0]["id"], sent["id"])
        self.assertEqual(agy_inbox[0]["to"], ["agy#ppa"])

        codex_inbox = self.store.list_inbox("codex", unread_only=True)
        self.assertEqual([m["id"] for m in codex_inbox], [sent["id"]])
        self.assertEqual(codex_inbox[0]["cc"], ["codex#review-1"])

        loaded = self.store.read_message(sent["id"], agent_id="agy")
        self.assertEqual(loaded["to"], ["agy#ppa"])
        self.assertFalse(loaded["is_read"])

        # Self-send with agent#session still shows up unread in own inbox
        self_msg = self.store.send_message(
            from_agent="agy",
            to=["agy#ppa"],
            subject="Self reminder",
            body="Check ppa benchmarks",
        )
        agy_inbox_ids = [m["id"] for m in self.store.list_inbox("agy", unread_only=True)]
        self.assertIn(self_msg["id"], agy_inbox_ids)

    def test_target_session_frontmatter_round_trip_and_omission(self) -> None:
        msg_without = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            subject="No explicit target session",
            body="Regular message.",
        )
        self.assertNotIn("target_session", msg_without)
        raw_files = sorted((self.home / "messages").glob(f"{msg_without['id']}_*.md"))
        self.assertEqual(len(raw_files), 1)
        raw_text_without = raw_files[0].read_text(encoding="utf-8")
        self.assertNotIn("target_session:", raw_text_without)

        inbox_without = self.store.list_inbox("agy", unread_only=True)
        self.assertEqual(len(inbox_without), 1)
        self.assertNotIn("target_session", inbox_without[0])

        msg_with = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            subject="Explicit target session",
            body="Direct to s2.",
            target_session="s2",
        )
        self.assertEqual(msg_with.get("target_session"), "s2")
        raw_files_with = sorted((self.home / "messages").glob(f"{msg_with['id']}_*.md"))
        self.assertEqual(len(raw_files_with), 1)
        raw_text_with = raw_files_with[0].read_text(encoding="utf-8")
        self.assertIn("target_session: s2", raw_text_with)

        read_back = self.store.read_message(msg_with["id"], agent_id="agy")
        self.assertEqual(read_back.get("target_session"), "s2")

        inbox_map = {m["id"]: m for m in self.store.list_inbox("agy", unread_only=True)}
        self.assertEqual(inbox_map[msg_with["id"]].get("target_session"), "s2")

        # Direct Message dataclass round-trip check
        m_none = Message(
            id="01J00000000000000000000001",
            type="note",
            from_agent="cc",
            to=["agy"],
            subject="S",
            body="hello",
            created_at="2026-12-16T00:00:00.000Z",
            node="n1",
            thread_id="01J00000000000000000000001",
        )
        self.assertNotIn("target_session", m_none.to_frontmatter())
        m_set = Message.from_dict(
            {**m_none.to_frontmatter(), "target_session": "agy-s2"}, body="hi"
        )
        self.assertEqual(m_set.target_session, "agy-s2")
        self.assertEqual(m_set.to_frontmatter()["target_session"], "agy-s2")


class TestRoutingLevels(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="node-a")
        self.store.init()
        self.router = MailRouter(self.store)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_l1_explicit_beats_thread_plan_and_workspace(self) -> None:
        self.store.create_plan(
            plan_id="plan-core",
            title="Core plan",
            created_by="cc",
            participants=["agy"],
        )
        root = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            plan_id="plan-core",
            repo="/tmp/ws/core-repo",
            subject="Thread root",
            body="Initial message",
        )
        # s1 owns the thread, plan, and workspace; s2 has nothing registered
        self.router.register_session(
            agent="agy",
            session_id="s1",
            workspace="/tmp/ws/core-repo",
            owned_threads=[root["thread_id"]],
            owned_plans=["plan-core"],
            keywords=["core"],
        )
        self.router.register_session(agent="agy", session_id="s2")

        # L1 via to=["agy#s2"]
        msg_hash = self.store.send_message(
            from_agent="cc",
            to=["agy#s2"],
            reply_to=root["id"],
            repo="/tmp/ws/core-repo",
            subject="Explicit hash target",
            body="Go directly to s2",
        )
        dec_hash = self.router.route_message(msg_hash, agent="agy")
        self.assertEqual(dec_hash["action"], "offered")
        self.assertEqual(dec_hash["route_level"], "L1_explicit")
        self.assertEqual(dec_hash["offer"]["target_session"], "s2")

        # L1 via target_session="s2"
        msg_field = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            reply_to=root["id"],
            repo="/tmp/ws/core-repo",
            subject="Explicit field target",
            body="Also go directly to s2",
            target_session="s2",
        )
        dec_field = self.router.route_message(msg_field, agent="agy")
        self.assertEqual(dec_field["action"], "offered")
        self.assertEqual(dec_field["route_level"], "L1_explicit")
        self.assertEqual(dec_field["offer"]["target_session"], "s2")

    def test_l2_strong_binding_precedence_and_legacy_monitor_delegation(self) -> None:
        self.store.create_plan(
            plan_id="plan-net",
            title="Network Plan",
            created_by="agy",
            participants=["cc"],
        )
        root = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            plan_id="plan-net",
            repo="/tmp/ws/net-service",
            subject="Network task",
            body="Work on grpc router",
        )

        # Register 3 workers: thread owner, plan owner, context matcher
        self.router.register_session(
            agent="cc",
            session_id="cc-thread",
            owned_threads=[root["thread_id"]],
        )
        self.router.register_session(
            agent="cc",
            session_id="cc-plan",
            owned_plans=["plan-net"],
        )
        self.router.register_session(
            agent="cc",
            session_id="cc-ctx",
            workspace="/tmp/ws/net-service",
            keywords=["grpc", "router"],
        )

        # Owned thread beats owned plan & L3 context
        dec1 = self.router.route_message(root, agent="cc")
        self.assertEqual(dec1["action"], "offered")
        self.assertEqual(dec1["route_level"], "L2_thread")
        self.assertEqual(dec1["offer"]["target_session"], "cc-thread")

        # New message on same plan (different thread): owned plan beats L3 context
        msg_plan = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            plan_id="plan-net",
            repo="/tmp/ws/net-service",
            subject="Another thread in plan-net",
            body="grpc router follow-up",
        )
        dec2 = self.router.route_message(msg_plan, agent="cc")
        self.assertEqual(dec2["action"], "offered")
        self.assertEqual(dec2["route_level"], "L2_plan")
        self.assertEqual(dec2["offer"]["target_session"], "cc-plan")

        # Legacy amail-monitor delegation when no live router session owns the thread
        msg_mon = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            repo="/tmp/ws/net-service",
            subject="Legacy monitored thread",
            body="Reply in monitored thread",
        )
        mark_owned(self.store, "cc", [msg_mon["thread_id"]])
        dec_mon = self.router.route_message(msg_mon, agent="cc")
        self.assertEqual(dec_mon["action"], "delegated_to_monitor")
        self.assertEqual(dec_mon["route_level"], "L2_monitor")
        self.assertEqual(dec_mon["thread_id"], msg_mon["thread_id"])

        # Once a live router session claims that thread, L2_thread takes precedence over monitor
        self.router.register_session(
            agent="cc",
            session_id="cc-new-owner",
            owned_threads=[msg_mon["thread_id"]],
        )
        dec_override = self.router.route_message(msg_mon, agent="cc")
        self.assertEqual(dec_override["action"], "offered")
        self.assertEqual(dec_override["route_level"], "L2_thread")
        self.assertEqual(dec_override["offer"]["target_session"], "cc-new-owner")

    def test_l3_context_scoring_workspace_keywords_and_idle_tiebreaker(self) -> None:
        # Worker A: workspace match (+10) + busy (0) = 10
        self.router.register_session(
            agent="agy",
            session_id="w-ws-busy",
            workspace="/tmp/projects/billing-svc",
            state="busy",
        )
        # Worker B: workspace match (+10) + idle (+1) = 11
        self.router.register_session(
            agent="agy",
            session_id="w-ws-idle",
            workspace="/tmp/projects/billing-svc",
            state="idle",
        )
        # Worker C: 2 keyword matches (+8) + idle (+1) = 9 (loses to workspace 11)
        self.router.register_session(
            agent="agy",
            session_id="w-kw-only",
            keywords=["invoice", "stripe"],
            state="idle",
        )
        # Worker D: workspace match (+10) + 1 keyword (+4) + busy (0) = 14 (beats 11)
        self.router.register_session(
            agent="agy",
            session_id="w-ws-kw",
            workspace="/tmp/projects/billing-svc",
            keywords=["invoice"],
            state="busy",
        )

        msg1 = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            repo="billing-svc",
            subject="Fix invoice retry on stripe",
            body="Handle transient errors.",
        )
        dec1 = self.router.route_message(msg1, agent="agy")
        self.assertEqual(dec1["action"], "offered")
        self.assertEqual(dec1["route_level"], "L3_context")
        self.assertEqual(dec1["offer"]["target_session"], "w-ws-kw")
        self.assertIn("score=14", dec1["route_reason"])

        # Without the keyword, workspace+idle (11) beats workspace+busy (10)
        self.router.unregister_session("w-ws-kw")
        msg2 = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            repo="billing-svc",
            subject="Update README",
            body="Documentation tweak.",
        )
        dec2 = self.router.route_message(msg2, agent="agy")
        self.assertEqual(dec2["action"], "offered")
        self.assertEqual(dec2["route_level"], "L3_context")
        self.assertEqual(dec2["offer"]["target_session"], "w-ws-idle")
        self.assertIn("score=11", dec2["route_reason"])

        # Keyword-only match (+4 + 1 idle = 5) when repo doesn't match workspace
        msg3 = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            repo="other-repo",
            subject="Stripe webhook change",
            body="Please check.",
        )
        dec3 = self.router.route_message(msg3, agent="agy")
        self.assertEqual(dec3["action"], "offered")
        self.assertEqual(dec3["route_level"], "L3_context")
        self.assertEqual(dec3["offer"]["target_session"], "w-kw-only")
        self.assertIn("score=5", dec3["route_reason"])

    def test_l4_router_session_fallback_and_l5_policies(self) -> None:
        # Worker with unrelated workspace/keywords
        self.router.register_session(
            agent="agy",
            session_id="w-unrelated",
            workspace="/tmp/projects/unrelated",
            keywords=["quantum"],
        )
        msg = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            repo="docs-site",
            subject="General question",
            body="No keywords match here.",
        )

        # No router session -> L5 policy applies
        dec_spawn = self.router.route_message(msg, agent="agy", unmatched_policy="spawn")
        self.assertEqual(dec_spawn["action"], "spawn")
        self.assertEqual(dec_spawn["route_level"], "L5_spawn")

        dec_wait = self.router.route_message(msg, agent="agy", unmatched_policy="wait")
        self.assertEqual(dec_wait["action"], "wait")
        self.assertEqual(dec_wait["route_level"], "L5_wait")

        # Register a role="router" session -> unmatched routes to L4_router_session
        self.router.register_session(
            agent="agy",
            session_id="agy-triage",
            role="router",
            label="Main Triage",
        )
        dec_l4 = self.router.route_message(msg, agent="agy")
        self.assertEqual(dec_l4["action"], "offered")
        self.assertEqual(dec_l4["route_level"], "L4_router_session")
        self.assertEqual(dec_l4["offer"]["target_session"], "agy-triage")


class TestOfferNegotiation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="node-a")
        self.store.init()
        self.router = MailRouter(self.store)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_accept_offer_by_prefix_claims_thread_for_followups(self) -> None:
        self.router.register_session(
            agent="agy",
            session_id="agy-alpha",
            keywords=["metrics"],
        )
        self.router.register_session(
            agent="agy",
            session_id="agy-beta",
            workspace="/tmp/ws/other",
            keywords=["metrics", "prometheus"],
        )

        msg1 = self.store.send_message(
            from_agent="cc",
            to=["agy#agy-alpha"],
            subject="Initial metrics thread",
            body="Please inspect prometheus metrics.",
            msg_type="handoff",
        )
        dec1 = self.router.route_message(msg1, agent="agy")
        self.assertEqual(dec1["action"], "offered")
        offer_id = dec1["offer"]["offer_id"]

        # Accept using unique short prefix
        acc = self.router.accept_offer(offer_id[:12], session_id="agy-alpha")
        self.assertEqual(acc["offer"]["status"], "accepted")
        self.assertIsNotNone(acc["offer"]["decided_at"])
        self.assertIn(msg1["thread_id"], acc["session"]["owned_threads"])
        self.assertEqual(acc["message"]["id"], msg1["id"])
        self.assertEqual(acc["message"]["body"].strip(), "Please inspect prometheus metrics.")

        # Re-routing msg1 reports already_accepted
        recheck = self.router.route_message(msg1, agent="agy")
        self.assertEqual(recheck["action"], "already_accepted")
        self.assertEqual(recheck["session_id"], "agy-alpha")

        # Follow-up reply (without explicit #session) routes automatically via L2_thread to agy-alpha
        # even though agy-beta has a stronger L3 keyword match
        msg2 = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            reply_to=msg1["id"],
            subject="Follow-up on prometheus metrics",
            body="Adding more prometheus details.",
        )
        dec2 = self.router.route_message(msg2, agent="agy")
        self.assertEqual(dec2["action"], "offered")
        self.assertEqual(dec2["route_level"], "L2_thread")
        self.assertEqual(dec2["offer"]["target_session"], "agy-alpha")

    def test_decline_offer_cascades_l3_to_l4_to_l5_without_reoffering(self) -> None:
        self.router.register_session(
            agent="agy",
            session_id="w1",
            workspace="/tmp/ws/app",
            keywords=["deploy"],
        )
        self.router.register_session(
            agent="agy",
            session_id="w2",
            keywords=["deploy"],
        )
        self.router.register_session(
            agent="agy",
            session_id="triage-router",
            role="router",
        )

        msg = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            repo="app",
            subject="Deploy pipeline issue",
            body="Investigate deploy failure.",
        )

        # First offer -> w1 (L3 workspace + keyword)
        d1 = self.router.route_message(msg, agent="agy")
        self.assertEqual(d1["route_level"], "L3_context")
        self.assertEqual(d1["offer"]["target_session"], "w1")

        # w1 declines -> immediately re-routes to w2 (L3 keyword)
        dec1 = self.router.decline_offer(
            d1["offer"]["offer_id"][:12],
            session_id="w1",
            reason="focused on another PR",
        )
        self.assertEqual(dec1["offer"]["status"], "declined")
        self.assertEqual(dec1["offer"]["decision_reason"], "focused on another PR")
        nxt1 = dec1["next_route"]
        self.assertEqual(nxt1["action"], "offered")
        self.assertEqual(nxt1["route_level"], "L3_context")
        self.assertEqual(nxt1["offer"]["target_session"], "w2")

        # w2 declines -> immediately re-routes to triage-router (L4)
        dec2 = self.router.decline_offer(
            nxt1["offer"]["offer_id"],
            session_id="w2",
            reason="wrong branch",
        )
        nxt2 = dec2["next_route"]
        self.assertEqual(nxt2["action"], "offered")
        self.assertEqual(nxt2["route_level"], "L4_router_session")
        self.assertEqual(nxt2["offer"]["target_session"], "triage-router")

        # triage-router declines -> cascades to L5_spawn (never re-offers to w1/w2/triage-router)
        dec3 = self.router.decline_offer(
            nxt2["offer"]["offer_id"],
            session_id="triage-router",
            reason="needs fresh session",
            unmatched_policy="spawn",
        )
        nxt3 = dec3["next_route"]
        self.assertEqual(nxt3["action"], "spawn")
        self.assertEqual(nxt3["route_level"], "L5_spawn")
        self.assertEqual(set(nxt3["attempted_sessions"]), {"w1", "w2", "triage-router"})

        # Subsequent route_message still yields L5_spawn, never re-offering to decliners
        again = self.router.route_message(msg, agent="agy", unmatched_policy="spawn")
        self.assertEqual(again["action"], "spawn")

    def test_transfer_offer_creates_direct_pending_offer_for_recipient(self) -> None:
        self.router.register_session(agent="agy", session_id="agy-triage", role="router")
        self.router.register_session(agent="agy", session_id="agy-ppa")

        msg = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            subject="PPA tuning",
            body="Need power profiling.",
        )
        d1 = self.router.route_message(msg, agent="agy")
        self.assertEqual(d1["offer"]["target_session"], "agy-triage")

        # Transfer to same session or missing session raises errors
        with self.assertRaises(ValidationError):
            self.router.transfer_offer(d1["offer"]["offer_id"], to_session="agy-triage")
        with self.assertRaises(NotFoundError):
            self.router.transfer_offer(d1["offer"]["offer_id"], to_session="does-not-exist")

        tr = self.router.transfer_offer(
            d1["offer"]["offer_id"][:12],
            to_session="agy-ppa",
            from_session="agy-triage",
            reason="PPA specialist",
        )
        self.assertEqual(tr["previous_offer"]["status"], "transferred")
        self.assertEqual(tr["previous_offer"]["transferred_to"], "agy-ppa")
        self.assertEqual(tr["previous_offer"]["decision_reason"], "PPA specialist")

        new_offer = tr["new_offer"]
        self.assertEqual(new_offer["status"], "pending")
        self.assertEqual(new_offer["target_session"], "agy-ppa")
        self.assertEqual(new_offer["route_level"], "transfer")
        self.assertIn("agy-triage", new_offer["route_reason"])
        self.assertIn("PPA specialist", new_offer["route_reason"])

        # Recipient accepts the transferred offer
        acc = self.router.accept_offer(new_offer["offer_id"], session_id="agy-ppa")
        self.assertEqual(acc["offer"]["status"], "accepted")
        self.assertIn(msg["thread_id"], acc["session"]["owned_threads"])

    def test_offer_ttl_expiry_advances_to_next_candidate_and_spawn(self) -> None:
        self.router.register_session(
            agent="agy",
            session_id="w-fast",
            workspace="/tmp/ws/sim",
        )
        self.router.register_session(
            agent="agy",
            session_id="triage",
            role="router",
        )

        msg = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            repo="sim",
            subject="Sim run",
            body="Check simulator output.",
        )

        # Tiny TTL offer to w-fast
        d1 = self.router.route_message(msg, agent="agy", offer_ttl_seconds=0.05)
        self.assertEqual(d1["offer"]["target_session"], "w-fast")

        time.sleep(0.08)
        expired = self.router.expire_stale_offers()
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["offer_id"], d1["offer"]["offer_id"])
        self.assertEqual(expired[0]["status"], "expired")
        self.assertEqual(expired[0]["decision_reason"], "offer_expired")

        # Next route advances to L4 router (skipping w-fast)
        d2 = self.router.route_message(msg, agent="agy", offer_ttl_seconds=0.05)
        self.assertEqual(d2["action"], "offered")
        self.assertEqual(d2["route_level"], "L4_router_session")
        self.assertEqual(d2["offer"]["target_session"], "triage")

        # Let triage's offer expire too -> route_message auto-expires and advances to L5_spawn
        time.sleep(0.08)
        d3 = self.router.route_message(msg, agent="agy", unmatched_policy="spawn")
        self.assertEqual(d3["action"], "spawn")
        self.assertEqual(d3["route_level"], "L5_spawn")
        self.assertEqual(set(d3["attempted_sessions"]), {"w-fast", "triage"})


class TestSubprocessWaitWakeup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="node-a")
        self.store.init()
        self.router = MailRouter(self.store)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_session_wait_once_wakes_on_offer(self) -> None:
        self.router.register_session(agent="agy", session_id="agy-ppa")
        proc = subprocess.Popen(
            [
                sys.executable,
                str(AMAIL_BIN),
                "session",
                "wait",
                "--home",
                str(self.home),
                "--session",
                "agy-ppa",
                "--once",
                "--interval",
                "0.1",
                "--timeout",
                "5",
                "--json",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_clean_env(),
        )
        try:
            time.sleep(0.2)
            msg = self.store.send_message(
                from_agent="cc",
                to=["agy#agy-ppa"],
                subject="Wake ppa session",
                body="Offer payload for ppa.",
            )
            dec = self.router.route_message(msg, agent="agy")
            self.assertEqual(dec["action"], "offered")

            t0 = time.monotonic()
            stdout, stderr = proc.communicate(timeout=4.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 0, msg=f"stderr={stderr!r}")
            self.assertLess(elapsed, 3.0)
            offers = json.loads(stdout)
            self.assertEqual(len(offers), 1)
            self.assertEqual(offers[0]["offer_id"], dec["offer"]["offer_id"])
            self.assertEqual(offers[0]["msg_id"], msg["id"])
            self.assertEqual(offers[0]["target_session"], "agy-ppa")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_session_wait_stream_emits_offer_line_and_exits_on_timeout(self) -> None:
        self.router.register_session(agent="agy", session_id="agy-stream")
        proc = subprocess.Popen(
            [
                sys.executable,
                str(AMAIL_BIN),
                "session",
                "wait",
                "--home",
                str(self.home),
                "--session",
                "agy-stream",
                "--stream",
                "--interval",
                "0.1",
                "--timeout",
                "0.7",
                "--json",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_clean_env(),
        )
        try:
            time.sleep(0.15)
            msg = self.store.send_message(
                from_agent="cc",
                to=["agy#agy-stream"],
                subject="Streamed offer",
                body="Stream test body.",
            )
            dec = self.router.route_message(msg, agent="agy")
            self.assertEqual(dec["action"], "offered")

            stdout, stderr = proc.communicate(timeout=4.0)
            self.assertEqual(proc.returncode, 0, msg=f"stderr={stderr!r}")
            lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            streamed = json.loads(lines[0])
            self.assertEqual(streamed["offer_id"], dec["offer"]["offer_id"])
            self.assertEqual(streamed["target_session"], "agy-stream")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


class TestWatcherRouterIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "store"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.record_file = self.root / "invocations.jsonl"
        self.mock_claude = _create_mock_adapter(
            directory=self.root,
            name="claude",
            adapter_kind="claude",
            record_file=self.record_file,
            session_id="sess-cold-99",
        )
        self.store = MailStore(home=self.home, node="node-a")
        self.store.init()
        self.router = MailRouter(self.store)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_watcher(
        self,
        *,
        offer_ttl_seconds: float = 60.0,
        unmatched_policy: str = "spawn",
        max_auto_hops: int = 5,
    ) -> MailWatcher:
        cfg = default_watch_config(
            agents=["cc"],
            workspace=str(self.workspace),
            max_auto_hops=max_auto_hops,
            routing_mode="router",
            unmatched_policy=unmatched_policy,
            offer_ttl_seconds=offer_ttl_seconds,
        )
        cfg["agents"]["cc"]["adapter"] = "claude"
        cfg["agents"]["cc"]["binary"] = str(self.mock_claude)
        return MailWatcher(home=self.home, node="node-a", config=cfg, quiet=True)

    def test_wait_session_offer_then_decline_falls_back_to_cold_spawn_with_guidance(self) -> None:
        self.router.register_session(
            agent="cc",
            session_id="cc-live-1",
            workspace=str(self.workspace),
            wake_mode="wait",
        )
        msg = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo=str(self.workspace),
            subject="Implement parser",
            body="Please implement the parser.",
            expects_reply=True,
        )

        watcher = self._make_watcher()

        # First poll offers to warm wait session without cold-spawning
        p1 = watcher.poll_once()
        self.assertEqual(len(p1["dispatches"]), 1)
        d1 = p1["dispatches"][0]
        self.assertEqual(d1["status"], "routed_offer")
        self.assertEqual(d1["target_session"], "cc-live-1")
        self.assertTrue(d1["offer_id"])
        self.assertEqual(_read_invocations(self.record_file), [])

        # Second poll while offer is still pending -> offer_pending, still 0 spawns
        p2 = watcher.poll_once()
        self.assertEqual(p2["dispatches"][0]["status"], "offer_pending")
        self.assertEqual(_read_invocations(self.record_file), [])

        # Live session declines; no other session exists -> next poll cold-spawns with router note
        self.router.decline_offer(d1["offer_id"], session_id="cc-live-1", reason="at capacity")

        p3 = watcher.poll_once()
        self.assertEqual(len(p3["dispatches"]), 1)
        d3 = p3["dispatches"][0]
        self.assertEqual(d3["status"], "succeeded")

        invocations = _read_invocations(self.record_file)
        self.assertEqual(len(invocations), 1)
        prompt = invocations[0]["prompt"]
        self.assertIn("mail_session_register", prompt)
        self.assertIn("amail session wait", prompt)
        self.assertIn(msg["thread_id"], prompt)

        # Further poll does NOT re-spawn
        p4 = watcher.poll_once()
        self.assertEqual(p4["dispatches"], [])
        self.assertEqual(len(_read_invocations(self.record_file)), 1)

    def test_wait_session_offer_expiry_falls_back_to_cold_spawn(self) -> None:
        self.router.register_session(
            agent="cc",
            session_id="cc-idle-exp",
            workspace=str(self.workspace),
            wake_mode="wait",
        )
        self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo=str(self.workspace),
            subject="Expiry fallback",
            body="Test TTL expiry fallback.",
        )

        watcher = self._make_watcher(offer_ttl_seconds=0.05)
        p1 = watcher.poll_once()
        self.assertEqual(p1["dispatches"][0]["status"], "routed_offer")
        self.assertEqual(_read_invocations(self.record_file), [])

        time.sleep(0.08)
        p2 = watcher.poll_once()
        self.assertEqual(p2["dispatches"][0]["status"], "succeeded")
        invocations = _read_invocations(self.record_file)
        self.assertEqual(len(invocations), 1)
        self.assertIn("mail_session_register", invocations[0]["prompt"])

    def test_resume_session_invokes_adapter_with_resume_id(self) -> None:
        self.router.register_session(
            agent="cc",
            session_id="cc-warm",
            workspace=str(self.workspace),
            wake_mode="resume",
            resume_id="sess-warm-42",
        )
        msg = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo=str(self.workspace),
            subject="Resume warm session",
            body="Continue warm session work.",
        )

        watcher = self._make_watcher()
        p1 = watcher.poll_once()
        self.assertEqual(len(p1["dispatches"]), 1)
        d1 = p1["dispatches"][0]
        self.assertEqual(d1["status"], "succeeded")
        self.assertEqual(d1["wake_mode"], "resume")
        self.assertEqual(d1["target_session"], "cc-warm")

        invocations = _read_invocations(self.record_file)
        self.assertEqual(len(invocations), 1)
        argv = invocations[0]["argv"]
        self.assertIn("--resume", argv)
        resume_idx = argv.index("--resume")
        self.assertEqual(argv[resume_idx + 1], "sess-warm-42")
        self.assertEqual(invocations[0]["env"]["AMAIL_SESSION_ID"], "sess-warm-42")

        # Offer was auto-accepted and session owns the thread
        accepted = self.router.list_offers(session_id="cc-warm", status="accepted")
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["msg_id"], msg["id"])
        sessions = self.router.list_sessions(agent="cc")
        self.assertIn(msg["thread_id"], sessions[0]["owned_threads"])

    def test_max_auto_hops_breaker_escalates_in_router_mode(self) -> None:
        # Register a live session so routing WOULD offer if breaker didn't trip
        self.router.register_session(
            agent="cc",
            session_id="cc-warm",
            workspace=str(self.workspace),
            wake_mode="resume",
            resume_id="sess-warm-42",
        )
        watcher = self._make_watcher(max_auto_hops=1)

        msg1 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo=str(self.workspace),
            subject="Hop 1",
            body="First hop.",
        )
        p1 = watcher.poll_once()
        self.assertEqual(p1["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.record_file)), 1)

        # Second message on same thread trips max_auto_hops=1 before routing
        msg2 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            reply_to=msg1["id"],
            msg_type="handoff",
            repo=str(self.workspace),
            subject="Hop 2 should trip breaker",
            body="Second hop.",
        )
        p2 = watcher.poll_once()
        self.assertEqual(len(p2["dispatches"]), 1)
        d2 = p2["dispatches"][0]
        self.assertEqual(d2["status"], "escalated")
        self.assertTrue(d2["escalation_msg_id"])
        # No second adapter invocation and no new pending offer for msg2
        self.assertEqual(len(_read_invocations(self.record_file)), 1)
        self.assertEqual(self.router.list_offers(session_id="cc-warm", status="pending"), [])

        # Verify escalation blocker reached human
        human_inbox = self.store.list_inbox("human", unread_only=True)
        esc_msgs = [m for m in human_inbox if m["from"] == WATCH_AGENT_ID]
        self.assertEqual(len(esc_msgs), 1)
        self.assertEqual(esc_msgs[0]["type"], "blocker")
        self.assertEqual(esc_msgs[0]["thread_id"], msg2["thread_id"])

    def test_unmatched_policy_wait_does_not_spawn_adapter(self) -> None:
        self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo=str(self.workspace),
            subject="Wait for live session",
            body="Do not cold spawn when unmatched_policy is wait.",
        )
        watcher = self._make_watcher(unmatched_policy="wait")
        res = watcher.poll_once()
        self.assertEqual(len(res["dispatches"]), 1)
        self.assertEqual(res["dispatches"][0]["status"], "waiting_for_session")
        self.assertEqual(res["dispatches"][0]["route_level"], "L5_wait")
        self.assertEqual(_read_invocations(self.record_file), [])


class TestCLIAndMCPIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "store"
        self.store = MailStore(home=self.home, node="node-a")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_amail(self, *args: str) -> Any:
        proc = subprocess.run(
            [
                sys.executable,
                str(AMAIL_BIN),
                *args,
                "--home",
                str(self.home),
                "--node",
                "node-a",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=_clean_env(),
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"amail {' '.join(args)} failed (rc={proc.returncode}): stdout={proc.stdout!r} stderr={proc.stderr!r}",
        )
        return json.loads(proc.stdout)

    def test_cli_session_and_router_roundtrip(self) -> None:
        s1 = self._run_amail(
            "session",
            "register",
            "--as",
            "agy",
            "--session",
            "agy-w1",
            "--label",
            "Worker 1",
            "--workspace",
            "/tmp/ws/core",
            "--keywords",
            "router,cli",
        )
        self.assertEqual(s1["session_id"], "agy-w1")
        self.assertTrue(s1["is_live"])

        s2 = self._run_amail(
            "session",
            "register",
            "--as",
            "agy",
            "--session",
            "agy-w2",
            "--role",
            "router",
            "--label",
            "Triage",
        )
        self.assertEqual(s2["role"], "router")

        sessions = self._run_amail("session", "list", "--as", "agy")
        self.assertEqual({s["session_id"] for s in sessions}, {"agy-w1", "agy-w2"})

        hb = self._run_amail("session", "heartbeat", "--session", "agy-w1", "--state", "busy")
        self.assertEqual(hb["state"], "busy")

        msg1 = self._run_amail(
            "send",
            "--from",
            "cc",
            "--to",
            "agy",
            "--target-session",
            "agy-w1",
            "--type",
            "handoff",
            "--subject",
            "CLI route test",
            "--body",
            "Test transfer and accept via CLI.",
        )
        self.assertEqual(msg1["target_session"], "agy-w1")

        routed = self._run_amail("router", "route", msg1["id"][:12], "--as", "agy")
        self.assertEqual(routed["action"], "offered")
        self.assertEqual(routed["route_level"], "L1_explicit")
        offer1_id = routed["offer"]["offer_id"]

        offers = self._run_amail("session", "offers", "--session", "agy-w1")
        self.assertEqual([o["offer_id"] for o in offers], [offer1_id])

        st = self._run_amail("router", "status", "--as", "agy")
        self.assertEqual(st["live_session_count"], 2)
        self.assertEqual(st["pending_offer_count"], 1)

        transferred = self._run_amail(
            "session",
            "transfer",
            offer1_id[:12],
            "--to",
            "agy-w2",
            "--from",
            "agy-w1",
            "--reason",
            "hand off to triage",
        )
        self.assertEqual(transferred["previous_offer"]["status"], "transferred")
        offer2_id = transferred["new_offer"]["offer_id"]
        self.assertEqual(transferred["new_offer"]["target_session"], "agy-w2")

        accepted = self._run_amail(
            "session",
            "accept",
            offer2_id[:12],
            "--session",
            "agy-w2",
        )
        self.assertEqual(accepted["offer"]["status"], "accepted")
        self.assertEqual(accepted["message"]["id"], msg1["id"])

        # Send second message, route to agy-w1, decline -> cascades to agy-w2
        msg2 = self._run_amail(
            "send",
            "--from",
            "cc",
            "--to",
            "agy#agy-w1",
            "--subject",
            "Decline test",
            "--body",
            "Decline from CLI.",
        )
        r2 = self._run_amail("router", "route", msg2["id"][:12], "--as", "agy")
        self.assertEqual(r2["offer"]["target_session"], "agy-w1")

        declined = self._run_amail(
            "session",
            "decline",
            r2["offer"]["offer_id"][:12],
            "--session",
            "agy-w1",
            "--reason",
            "busy now",
        )
        self.assertEqual(declined["offer"]["status"], "declined")
        self.assertEqual(declined["next_route"]["action"], "offered")
        self.assertEqual(declined["next_route"]["offer"]["target_session"], "agy-w2")

        # Unregister agy-w2 expires its pending offer
        unreg = self._run_amail("session", "unregister", "--session", "agy-w2")
        self.assertTrue(unreg["unregistered"])
        self.assertEqual(len(unreg["expired_offers"]), 1)

        remaining = self._run_amail("session", "list", "--as", "agy")
        self.assertEqual([s["session_id"] for s in remaining], ["agy-w1"])

    def test_mcp_stdio_all_session_tools_and_target_session(self) -> None:
        client = _MCPStdioClient(["--home", str(self.home), "--node", "node-a", "--agent", "agy"])
        self.addCleanup(client.close)

        init_resp = client.request("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        client.notify("notifications/initialized")

        # 1. mail_session_register (s1 worker + s2 router)
        r_s1 = client.call_tool(
            "mail_session_register",
            {
                "session_id": "mcp-s1",
                "label": "MCP Worker",
                "workspace": "/tmp/ws/mcp",
                "keywords": ["stdio"],
            },
        )
        self.assertFalse(r_s1["isError"])
        s1_data = json.loads(r_s1["content"][0]["text"])
        self.assertEqual(s1_data["agent"], "agy")
        self.assertEqual(s1_data["session_id"], "mcp-s1")

        r_s2 = client.call_tool(
            "mail_session_register",
            {
                "agent": "agy",
                "session_id": "mcp-s2",
                "role": "router",
                "label": "MCP Triage",
            },
        )
        self.assertFalse(r_s2["isError"])

        # 2. mail_session_list
        r_list = client.call_tool("mail_session_list", {"agent": "agy"})
        self.assertFalse(r_list["isError"])
        listed = json.loads(r_list["content"][0]["text"])
        self.assertEqual({s["session_id"] for s in listed}, {"mcp-s1", "mcp-s2"})

        # 3. mail_send with target_session
        r_send1 = client.call_tool(
            "mail_send",
            {
                "from_agent": "cc",
                "to": ["agy"],
                "subject": "MCP targeted message",
                "body": "Testing MCP session tools.",
                "target_session": "mcp-s1",
            },
        )
        self.assertFalse(r_send1["isError"])
        msg1 = json.loads(r_send1["content"][0]["text"])
        self.assertEqual(msg1["target_session"], "mcp-s1")

        # Route via MailRouter so an offer is created for mcp-s1
        router = MailRouter(self.store)
        dec1 = router.route_message(msg1, agent="agy")
        self.assertEqual(dec1["action"], "offered")
        offer1_id = dec1["offer"]["offer_id"]

        # 4. mail_session_offers
        r_offers = client.call_tool("mail_session_offers", {"session_id": "mcp-s1"})
        self.assertFalse(r_offers["isError"])
        offers_data = json.loads(r_offers["content"][0]["text"])
        self.assertEqual([o["offer_id"] for o in offers_data], [offer1_id])

        # 5. mail_session_transfer (mcp-s1 -> mcp-s2)
        r_tr = client.call_tool(
            "mail_session_transfer",
            {
                "offer_id": offer1_id[:12],
                "to_session": "mcp-s2",
                "from_session": "mcp-s1",
                "reason": "triage should own",
            },
        )
        self.assertFalse(r_tr["isError"])
        tr_data = json.loads(r_tr["content"][0]["text"])
        self.assertEqual(tr_data["previous_offer"]["status"], "transferred")
        offer2_id = tr_data["new_offer"]["offer_id"]
        self.assertEqual(tr_data["new_offer"]["target_session"], "mcp-s2")

        # 6. mail_session_accept (mcp-s2 accepts transferred offer)
        r_acc = client.call_tool(
            "mail_session_accept",
            {"offer_id": offer2_id[:12], "session_id": "mcp-s2"},
        )
        self.assertFalse(r_acc["isError"])
        acc_data = json.loads(r_acc["content"][0]["text"])
        self.assertEqual(acc_data["offer"]["status"], "accepted")
        self.assertEqual(acc_data["message"]["id"], msg1["id"])
        self.assertIn(msg1["thread_id"], acc_data["session"]["owned_threads"])

        # 7. mail_session_decline (send second msg -> route to mcp-s1 -> decline -> cascades to mcp-s2)
        r_send2 = client.call_tool(
            "mail_send",
            {
                "from_agent": "cc",
                "to": ["agy#mcp-s1"],
                "subject": "Second MCP message",
                "body": "Will be declined by mcp-s1.",
            },
        )
        self.assertFalse(r_send2["isError"])
        msg2 = json.loads(r_send2["content"][0]["text"])
        dec2 = router.route_message(msg2, agent="agy")
        self.assertEqual(dec2["offer"]["target_session"], "mcp-s1")

        r_dec = client.call_tool(
            "mail_session_decline",
            {
                "offer_id": dec2["offer"]["offer_id"][:12],
                "session_id": "mcp-s1",
                "reason": "delegating to triage",
            },
        )
        self.assertFalse(r_dec["isError"])
        dec_data = json.loads(r_dec["content"][0]["text"])
        self.assertEqual(dec_data["offer"]["status"], "declined")
        self.assertEqual(dec_data["next_route"]["action"], "offered")
        self.assertEqual(dec_data["next_route"]["offer"]["target_session"], "mcp-s2")

        rc, stderr = client.close()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
