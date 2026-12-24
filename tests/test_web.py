from __future__ import annotations

import http.client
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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.store import MailStore
from agent_mail.sync import init_git_sync, sync_store
from agent_mail.web import create_server


def _git_bin() -> str:
    return "/usr/bin/git" if os.path.isfile("/usr/bin/git") else "git"


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_MAIL_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


class _LiveWebServerMixin:
    def _start_server(
        self,
        home: Path,
        node: str = "test-node",
        default_agent: str = "human",
    ) -> Tuple[Any, threading.Thread, str]:
        server = create_server(
            home=home,
            host="127.0.0.1",
            port=0,
            node=node,
            default_agent=default_agent,
            quiet=True,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address[0], server.server_address[1]
        return server, thread, f"http://{host}:{port}"

    def _stop_server(self, server: Any, thread: threading.Thread) -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    def _request_raw(
        self,
        base_url: str,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        req_headers = dict(headers or {})
        req = Request(f"{base_url}{path}", data=body, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except HTTPError as err:
            try:
                return err.code, dict(err.headers.items()), err.read()
            finally:
                err.close()

    def _request_json(
        self,
        base_url: str,
        method: str,
        path: str,
        payload: Optional[Any] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        full_path = path
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                full_path = f"{path}?{urlencode(filtered)}"

        body_bytes: Optional[bytes] = None
        headers: Dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        status, resp_headers, raw = self._request_raw(
            base_url, method, full_path, body=body_bytes, headers=headers
        )
        ctype = resp_headers.get("Content-Type", "")
        self.assertIn("application/json", ctype)  # type: ignore[attr-defined]
        data = json.loads(raw.decode("utf-8")) if raw else {}
        return status, data


class TestWebStaticAndRouting(unittest.TestCase, _LiveWebServerMixin):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_home"
        self.server, self.thread, self.base_url = self._start_server(self.home)

    def tearDown(self) -> None:
        self._stop_server(self.server, self.thread)
        self._tmpdir.cleanup()

    def test_static_files_and_head(self) -> None:
        status, headers, body = self._request_raw(self.base_url, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b"Agent Mail", body)
        self.assertIn(b"/static/app.js", body)
        self.assertIn(b"/static/app.css", body)
        self.assertIn(b"/static/vendor/marked.min.js", body)
        self.assertIn(b"/static/vendor/purify.min.js", body)
        self.assertIn(b"/static/vendor/mermaid.min.js", body)

        status, headers, body = self._request_raw(self.base_url, "GET", "/index.html")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))

        status, headers, css = self._request_raw(self.base_url, "GET", "/static/app.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("Content-Type", ""))
        self.assertGreater(len(css), 100)

        status, headers, js = self._request_raw(self.base_url, "GET", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertIn("application/javascript", headers.get("Content-Type", ""))
        self.assertGreater(len(js), 100)

        for vendor_file in ("marked.min.js", "purify.min.js", "mermaid.min.js"):
            v_status, v_headers, v_js = self._request_raw(
                self.base_url, "GET", f"/static/vendor/{vendor_file}"
            )
            self.assertEqual(v_status, 200)
            self.assertIn("application/javascript", v_headers.get("Content-Type", ""))
            self.assertGreater(len(v_js), 1000)

            vh_status, vh_headers, vh_body = self._request_raw(
                self.base_url, "HEAD", f"/static/vendor/{vendor_file}"
            )
            self.assertEqual(vh_status, 200)
            self.assertEqual(vh_body, b"")
            self.assertEqual(int(vh_headers.get("Content-Length", "0")), len(v_js))

        status, headers, head_body = self._request_raw(self.base_url, "HEAD", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertEqual(head_body, b"")
        self.assertEqual(int(headers.get("Content-Length", "0")), len(js))

    def test_static_path_traversal_and_not_found(self) -> None:
        host, port = self.server.server_address[0], self.server.server_address[1]

        # Raw un-normalized path traversal over http.client
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/static/../web.py")
            resp = conn.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, 403)
            data = json.loads(raw.decode("utf-8"))
            self.assertEqual(data["code"], "forbidden")
        finally:
            conn.close()

        # URL-encoded traversal
        status, data = self._request_json(self.base_url, "GET", "/static/%2e%2e/web.py")
        self.assertEqual(status, 403)
        self.assertEqual(data["code"], "forbidden")

        # Backslash traversal
        status, data = self._request_json(self.base_url, "GET", "/static/..%5cweb.py")
        self.assertEqual(status, 403)
        self.assertEqual(data["code"], "forbidden")

        # Vendor directory traversal & directory request
        status, data = self._request_json(self.base_url, "GET", "/static/vendor/%2e%2e/%2e%2e/web.py")
        self.assertEqual(status, 403)
        self.assertEqual(data["code"], "forbidden")

        status, data = self._request_json(self.base_url, "GET", "/static/vendor/")
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "not_found")

        # Missing static file -> 404
        status, data = self._request_json(self.base_url, "GET", "/static/missing-file.js")
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "not_found")

        # Unknown top-level route -> 404
        status, data = self._request_json(self.base_url, "GET", "/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "not_found")

    def test_method_not_allowed_and_bad_json(self) -> None:
        status, data = self._request_json(self.base_url, "DELETE", "/api/overview")
        self.assertEqual(status, 405)
        self.assertEqual(data["code"], "method_not_allowed")

        status, data = self._request_json(self.base_url, "POST", "/static/app.js", payload={})
        self.assertEqual(status, 405)
        self.assertEqual(data["code"], "method_not_allowed")

        # Malformed JSON body -> 400
        status, _hdrs, raw = self._request_raw(
            self.base_url,
            "POST",
            "/api/messages",
            body=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw.decode("utf-8"))["code"], "bad_request")

        # Non-object JSON body -> 400
        status, data = self._request_json(self.base_url, "POST", "/api/messages", payload=["nope"])
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "bad_request")

        # Unknown API route -> 404
        status, data = self._request_json(self.base_url, "GET", "/api/nonexistent")
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "not_found")

        status, data = self._request_json(self.base_url, "POST", "/api/nonexistent", payload={})
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "not_found")


class TestWebAPIEndToEnd(unittest.TestCase, _LiveWebServerMixin):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.home = Path(self._tmpdir.name) / "mail_home"
        self.server, self.thread, self.base_url = self._start_server(
            self.home, node="workstation-a", default_agent="human"
        )

    def tearDown(self) -> None:
        self._stop_server(self.server, self.thread)
        self._tmpdir.cleanup()

    def test_blocker_ack_explains_next_step_without_changing_state(self):
        mid = self.server.store.send_message(
            "agy", "human", "alert", "offline", msg_type="blocker"
        )["id"]
        status, data = self._request_json(
            self.base_url, "POST", "/api/messages/state", {"agent": "human", "msg_ids": [mid], "ack": True}
        )
        self.assertEqual(status, 400)
        self.assertTrue(data["reply_required"])
        self.assertIn("先回复", data["error"])
        self.assertNotIn("--force", data["error"])
        mail = self.server.store.read_message(mid, agent_id="human")
        self.assertTrue(mail["needs_reply"])
        self.assertFalse(mail["is_acked"] or mail["is_read"])

    def test_full_rest_workflow_and_response_contracts(self) -> None:
        # 1. GET /api/overview on empty store
        status, ov = self._request_json(self.base_url, "GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(ov["home"], str(self.home.resolve()))
        self.assertEqual(ov["node"], "workstation-a")
        self.assertEqual(ov["default_agent"], "human")
        self.assertEqual(ov["agent"], "human")
        self.assertTrue(ov["version"])
        self.assertEqual(
            set(ov["git"].keys()),
            {"is_repo", "remote", "branch", "commit", "dirty"},
        )
        self.assertFalse(ov["git"]["is_repo"])
        self.assertEqual(ov["claim_conflicts"], [])
        self.assertEqual(
            ov["counts"],
            {
                "attention": 0,
                "unread": 0,
                "total_messages": 0,
                "active_plans": 0,
                "active_claims": 0,
                "claim_conflicts": 0,
                "peers": 0,
            },
        )

        # 2. POST /api/peers/register & GET /api/peers
        for peer_payload in (
            {
                "agent": "human",
                "role": "Human-in-the-Loop Reviewer",
                "capabilities": ["review", "decisions"],
                "repos": ["agent_mail"],
                "note": "Online in Web UI",
            },
            {
                "agent": "agy",
                "role": "Architect",
                "capabilities": ["planning", "review"],
                "repos": ["agent_mail"],
                "note": "Coordinating release",
            },
            {
                "agent": "cc",
                "role": "Implementer",
                "capabilities": ["python", "tests"],
                "repos": ["agent_mail"],
                "note": "Working on backend",
            },
        ):
            status, res = self._request_json(
                self.base_url, "POST", "/api/peers/register", payload=peer_payload
            )
            self.assertEqual(status, 201)
            peer = res["peer"]
            for key in (
                "agent_id",
                "node",
                "role",
                "capabilities",
                "repos",
                "note",
                "registered_at",
                "last_seen_at",
            ):
                self.assertIn(key, peer)
            self.assertEqual(peer["agent_id"], peer_payload["agent"])
            self.assertEqual(peer["node"], "workstation-a")

        status, peers_res = self._request_json(self.base_url, "GET", "/api/peers")
        self.assertEqual(status, 200)
        self.assertEqual([p["agent_id"] for p in peers_res["peers"]], ["agy", "cc", "human"])

        status, filtered_peers = self._request_json(
            self.base_url, "GET", "/api/peers", params={"agent": "cc"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(filtered_peers["peers"]), 1)
        self.assertEqual(filtered_peers["peers"][0]["agent_id"], "cc")

        # 3. POST /api/plans, GET /api/plans, GET /api/plans/<id>, POST /api/plans/<id>/updates
        status, created_plan_res = self._request_json(
            self.base_url,
            "POST",
            "/api/plans",
            payload={
                "plan_id": "web-ui-rollout",
                "title": "Roll out Web UI",
                "created_by": "agy",
                "repo": "agent_mail",
                "branch": "feat/web-ui",
                "participants": ["agy", "cc"],
                "status": "active",
                "body": "## Plan\n- Ship REST API\n- Ship UI",
            },
        )
        self.assertEqual(status, 201)
        plan = created_plan_res["plan"]
        for key in (
            "id",
            "title",
            "status",
            "created_by",
            "created_at",
            "updated_at",
            "node",
            "repo",
            "branch",
            "participants",
            "body",
            "update_count",
        ):
            self.assertIn(key, plan)
        self.assertEqual(plan["id"], "web-ui-rollout")
        self.assertEqual(plan["status"], "active")

        # Update plan: add participant 'human' & post note
        status, upd_res = self._request_json(
            self.base_url,
            "POST",
            "/api/plans/web-ui-rollout/updates",
            payload={
                "agent": "cc",
                "note": "Backend REST API complete, inviting human for sign-off.",
                "add_participants": ["human"],
            },
        )
        self.assertEqual(status, 201)
        self.assertIn("update", upd_res)
        self.assertIn("plan", upd_res)
        upd = upd_res["update"]
        for key in (
            "id",
            "plan_id",
            "agent_id",
            "created_at",
            "node",
            "status",
            "add_participants",
            "note",
        ):
            self.assertIn(key, upd)
        self.assertEqual(upd["agent_id"], "cc")
        self.assertIn("human", upd_res["plan"]["participants"])
        self.assertEqual(len(upd_res["plan"]["updates"]), 1)

        # Create a second paused plan to test status filtering
        status, _ = self._request_json(
            self.base_url,
            "POST",
            "/api/plans",
            payload={
                "plan_id": "future-mobile",
                "title": "Mobile polish",
                "created_by": "human",
                "status": "paused",
            },
        )
        self.assertEqual(status, 201)

        status, plans_active = self._request_json(
            self.base_url, "GET", "/api/plans", params={"status": "active"}
        )
        self.assertEqual(status, 200)
        self.assertEqual([p["id"] for p in plans_active["plans"]], ["web-ui-rollout"])
        self.assertIn("update_count", plans_active["plans"][0])
        self.assertIn("message_count", plans_active["plans"][0])
        self.assertIn("active_claim_count", plans_active["plans"][0])

        # 4. POST /api/messages (fresh messages + reply inheritance)
        status, m1_res = self._request_json(
            self.base_url,
            "POST",
            "/api/messages",
            payload={
                "from_agent": "cc",
                "to": ["human"],
                "cc": ["agy"],
                "subject": "Please review Web UI endpoints",
                "body": "All 16 endpoints are ready for inspection.",
                "msg_type": "review.request",
                "plan_id": "web-ui-rollout",
                "priority": "high",
                "expects_reply": True,
                "repo": "agent_mail",
                "branch": "feat/web-ui",
                "commit": "abc1234",
                "touched_files": ["agent_mail/web.py", "agent_mail/static/app.js"],
                "refs": ["PR #1"],
            },
        )
        self.assertEqual(status, 201)
        m1 = m1_res["message"]
        for key in (
            "id",
            "type",
            "from",
            "to",
            "cc",
            "subject",
            "created_at",
            "node",
            "thread_id",
            "reply_to",
            "plan_id",
            "priority",
            "expects_reply",
            "repo",
            "branch",
            "commit",
            "touched_files",
            "refs",
            "body",
        ):
            self.assertIn(key, m1)
        self.assertEqual(m1["from"], "cc")
        self.assertEqual(m1["type"], "review.request")
        self.assertEqual(m1["thread_id"], m1["id"])
        time.sleep(0.002)

        # Reply omitting `to`, `subject`, `plan_id`, `thread_id` -> should inherit all!
        status, m2_res = self._request_json(
            self.base_url,
            "POST",
            "/api/messages",
            payload={
                "from_agent": "human",
                "reply_to": m1["id"][:12],
                "msg_type": "review.result",
                "body": "LGTM! Approved to merge.",
            },
        )
        self.assertEqual(status, 201)
        m2 = m2_res["message"]
        self.assertEqual(m2["reply_to"], m1["id"])
        self.assertEqual(m2["thread_id"], m1["id"])
        self.assertEqual(m2["plan_id"], "web-ui-rollout")
        self.assertEqual(m2["subject"], "Re: Please review Web UI endpoints")
        self.assertEqual(m2["to"], ["cc"])
        time.sleep(0.002)

        # Another message addressed via @plan:web-ui-rollout (should reach human!)
        status, m3_res = self._request_json(
            self.base_url,
            "POST",
            "/api/messages",
            payload={
                "from_agent": "agy",
                "to": ["@plan:web-ui-rollout"],
                "subject": "Blocker on CSS tokens",
                "body": "Need confirmation on dark mode contrast.",
                "msg_type": "blocker",
                "plan_id": "web-ui-rollout",
                "priority": "urgent",
            },
        )
        self.assertEqual(status, 201)
        m3 = m3_res["message"]
        time.sleep(0.002)

        # Unrelated peer-to-peer message (not addressed to human)
        status, m4_res = self._request_json(
            self.base_url,
            "POST",
            "/api/messages",
            payload={
                "from_agent": "agy",
                "to": ["cc"],
                "subject": "Internal benchmark note",
                "body": "Latency looks solid.",
                "msg_type": "note",
            },
        )
        self.assertEqual(status, 201)
        m4 = m4_res["message"]

        # 5. GET /api/messages views & filters
        # All Mail (4 messages)
        status, all_res = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "all"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(all_res["total"], 4)
        self.assertEqual(all_res["view"], "all")
        m1_summary = next(m for m in all_res["messages"] if m["id"] == m1["id"])
        self.assertEqual(m1_summary["reply_count"], 2)
        self.assertIn("body_preview", m1_summary)
        self.assertFalse(m1_summary["is_read"])
        self.assertFalse(m1_summary["is_acked"])
        self.assertFalse(m1_summary["is_archived"])

        # Inbox for human (m1 direct + m3 via @plan:web-ui-rollout; excludes m2 sent & m4 to cc)
        status, inbox_res = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "inbox"}
        )
        self.assertEqual(status, 200)
        self.assertEqual({m["id"] for m in inbox_res["messages"]}, {m1["id"], m3["id"]})

        # m2 directly answered m1. The unread blocker m3 still needs attention.
        status, att_res = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        self.assertEqual({m["id"] for m in att_res["messages"]}, {m3["id"]})

        # Sent for human (only m2)
        status, sent_res = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "sent"}
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in sent_res["messages"]], [m2["id"]])

        # Filters: q, type, plan_id, unread
        status, q_res = self._request_json(
            self.base_url,
            "GET",
            "/api/messages",
            params={"agent": "human", "view": "all", "q": "contrast"},
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in q_res["messages"]], [m3["id"]])

        status, type_res = self._request_json(
            self.base_url,
            "GET",
            "/api/messages",
            params={"agent": "human", "view": "all", "type": "blocker"},
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in type_res["messages"]], [m3["id"]])

        status, plan_res = self._request_json(
            self.base_url,
            "GET",
            "/api/messages",
            params={"agent": "human", "view": "all", "plan_id": "web-ui-rollout"},
        )
        self.assertEqual(status, 200)
        self.assertEqual({m["id"] for m in plan_res["messages"]}, {m1["id"], m2["id"], m3["id"]})

        # 6. GET /api/messages/<id> (read + mark_read) & GET /api/threads/<thread_id>
        status, read_res = self._request_json(
            self.base_url,
            "GET",
            f"/api/messages/{m1['id'][:12]}",
            params={"agent": "human", "mark_read": "true"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(read_res["message"]["id"], m1["id"])
        self.assertEqual(
            read_res["message"]["body"].strip(),
            "All 16 endpoints are ready for inspection.",
        )
        self.assertTrue(read_res["message"]["is_read"])
        self.assertFalse(read_res["message"]["is_acked"])

        # Reading the answered m1 does not reopen it or supply an ACK.
        status, att_after_read = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        self.assertEqual({m["id"] for m in att_after_read["messages"]}, {m3["id"]})

        # Unread filter now excludes m1
        status, unread_res = self._request_json(
            self.base_url,
            "GET",
            "/api/messages",
            params={"agent": "human", "view": "inbox", "unread": "true"},
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in unread_res["messages"]], [m3["id"]])

        # Thread fetch returns chronological [m1, m2]
        status, thread_res = self._request_json(
            self.base_url,
            "GET",
            f"/api/threads/{m1['thread_id'][:12]}",
            params={"agent": "human", "mark_read": "true"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(thread_res["thread_id"], m1["id"])
        self.assertEqual(thread_res["plan_id"], "web-ui-rollout")
        self.assertEqual(thread_res["count"], 2)
        self.assertEqual([m["id"] for m in thread_res["messages"]], [m1["id"], m2["id"]])
        self.assertTrue(all(m["is_read"] for m in thread_res["messages"]))

        # 7. POST /api/messages/state (batch read/ack/archive)
        # Ack m1 -> clears it from Needs Attention!
        status, state_res = self._request_json(
            self.base_url,
            "POST",
            "/api/messages/state",
            payload={"agent": "human", "msg_ids": [m1["id"]], "read": True, "ack": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(state_res["cursor"]["agent_id"], "human")
        self.assertTrue(state_res["cursor"]["ack"])

        status, att_after_ack = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "attention"}
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in att_after_ack["messages"]], [m3["id"]])

        # Archive m3 -> leaves attention/inbox/all, appears in archived
        status, arch_res = self._request_json(
            self.base_url,
            "POST",
            "/api/messages/state",
            payload={"agent": "human", "msg_ids": [m3["id"]], "read": True, "archive": True},
        )
        self.assertEqual(status, 200)
        self.assertTrue(arch_res["cursor"]["archive"])

        status, archived_view = self._request_json(
            self.base_url, "GET", "/api/messages", params={"agent": "human", "view": "archived"}
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in archived_view["messages"]], [m3["id"]])
        self.assertTrue(archived_view["messages"][0]["is_archived"])

        status, ov_mid = self._request_json(
            self.base_url, "GET", "/api/overview", params={"agent": "human"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(ov_mid["counts"]["attention"], 0)
        self.assertEqual(ov_mid["counts"]["unread"], 0)
        self.assertEqual(ov_mid["counts"]["total_messages"], 4)
        self.assertEqual(ov_mid["counts"]["peers"], 3)
        self.assertEqual(ov_mid["counts"]["active_plans"], 1)

        # 8. Claims: POST /api/claims, 409 conflict, force=true, GET /api/claims, POST /api/claims/<id>/release
        status, c1_res = self._request_json(
            self.base_url,
            "POST",
            "/api/claims",
            payload={
                "agent": "cc",
                "repo": "agent_mail",
                "branch": "feat/web-ui",
                "paths": ["agent_mail/static/**"],
                "plan_id": "web-ui-rollout",
                "ttl": "45m",
                "note": "Editing static frontend assets",
            },
        )
        self.assertEqual(status, 201)
        c1 = c1_res["claim"]
        for key in (
            "id",
            "agent_id",
            "node",
            "repo",
            "branch",
            "paths",
            "plan_id",
            "note",
            "created_at",
            "expires_at",
            "status",
            "is_active",
            "remaining_seconds",
        ):
            self.assertIn(key, c1)
        self.assertTrue(c1["is_active"])
        self.assertGreater(c1["remaining_seconds"], 2000)

        # Overlapping claim by another agent -> 409 claim_conflict with enriched conflicts
        status, conflict_res = self._request_json(
            self.base_url,
            "POST",
            "/api/claims",
            payload={
                "agent": "agy",
                "repo": "agent_mail",
                "paths": ["agent_mail/static/app.js"],
                "plan_id": "web-ui-rollout",
                "ttl": "30m",
            },
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict_res["code"], "claim_conflict")
        self.assertIn("error", conflict_res)
        self.assertEqual(len(conflict_res["conflicts"]), 1)
        self.assertEqual(conflict_res["conflicts"][0]["id"], c1["id"])
        self.assertEqual(conflict_res["conflicts"][0]["agent_id"], "cc")
        self.assertIn("remaining_seconds", conflict_res["conflicts"][0])
        self.assertGreater(conflict_res["conflicts"][0]["remaining_seconds"], 0)
        self.assertIn("overlapping_paths", conflict_res["conflicts"][0])

        # Force override -> 201 with conflicts recorded
        status, c2_res = self._request_json(
            self.base_url,
            "POST",
            "/api/claims",
            payload={
                "agent": "agy",
                "repo": "agent_mail",
                "paths": ["agent_mail/static/app.js"],
                "plan_id": "web-ui-rollout",
                "ttl": "30m",
                "force": True,
            },
        )
        self.assertEqual(status, 201)
        c2 = c2_res["claim"]
        self.assertEqual(c2["agent_id"], "agy")
        self.assertEqual(len(c2["conflicts"]), 1)

        # GET /api/plans/<id> shows enriched active_claims and recent_messages
        status, plan_detail_res = self._request_json(
            self.base_url,
            "GET",
            "/api/plans/web-ui-rollout",
            params={"recent_messages": 10},
        )
        self.assertEqual(status, 200)
        pd = plan_detail_res["plan"]
        self.assertEqual(pd["id"], "web-ui-rollout")
        self.assertEqual(len(pd["active_claims"]), 2)
        self.assertTrue(all("remaining_seconds" in c for c in pd["active_claims"]))
        self.assertEqual(len(pd["recent_messages"]), 3)
        self.assertEqual(len(pd["updates"]), 1)

        # GET /api/claims with filters (also surfaces overlapping active conflicts)
        status, claims_res = self._request_json(
            self.base_url,
            "GET",
            "/api/claims",
            params={"repo": "agent_mail", "plan_id": "web-ui-rollout"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(claims_res["claims"]), 2)
        self.assertEqual(len(claims_res["conflicts"]), 1)
        self.assertEqual(set(claims_res["conflicts"][0]["agents"]), {"cc", "agy"})
        self.assertEqual(claims_res["conflicts"][0]["repo"], "agent_mail")

        # GET /api/overview also surfaces active claim conflicts
        status, ov_conf = self._request_json(
            self.base_url, "GET", "/api/overview", params={"agent": "human"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(ov_conf["counts"]["claim_conflicts"], 1)
        self.assertEqual(len(ov_conf["claim_conflicts"]), 1)
        self.assertEqual(set(ov_conf["claim_conflicts"][0]["agents"]), {"cc", "agy"})

        # Release by non-owner without force -> 400
        status, bad_rel = self._request_json(
            self.base_url,
            "POST",
            f"/api/claims/{c1['id']}/release",
            payload={"agent": "human", "force": False},
        )
        self.assertEqual(status, 400)
        self.assertEqual(bad_rel["code"], "validation_error")

        # Force release by human -> 200
        status, rel_c1 = self._request_json(
            self.base_url,
            "POST",
            f"/api/claims/{c1['id']}/release",
            payload={"agent": "human", "force": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(rel_c1["claim"]["status"], "released")
        self.assertFalse(rel_c1["claim"]["is_active"])
        self.assertEqual(rel_c1["claim"]["remaining_seconds"], 0)

        # Normal release by owner -> 200
        status, rel_c2 = self._request_json(
            self.base_url,
            "POST",
            f"/api/claims/{c2['id']}/release",
            payload={"agent": "agy"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(rel_c2["claim"]["status"], "released")

        # Active claims now empty; include_inactive=true returns both
        status, active_now = self._request_json(self.base_url, "GET", "/api/claims")
        self.assertEqual(status, 200)
        self.assertEqual(active_now["claims"], [])

        status, all_claims = self._request_json(
            self.base_url, "GET", "/api/claims", params={"include_inactive": "true"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(all_claims["claims"]), 2)

    def test_validation_and_not_found_errors(self) -> None:
        # Invalid view
        status, data = self._request_json(
            self.base_url, "GET", "/api/messages", params={"view": "bogus"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        # Invalid msg type
        status, data = self._request_json(
            self.base_url, "GET", "/api/messages", params={"type": "invalid.type"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        # Invalid boolean & negative int query params
        status, data = self._request_json(
            self.base_url, "GET", "/api/messages", params={"unread": "maybe"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        status, data = self._request_json(
            self.base_url, "GET", "/api/messages", params={"limit": "-5"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        # Invalid plan status
        status, data = self._request_json(
            self.base_url, "GET", "/api/plans", params={"status": "unknown"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        # Missing required fields on POST endpoints
        status, data = self._request_json(
            self.base_url, "POST", "/api/messages", payload={"from_agent": "human", "body": "hi"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        status, data = self._request_json(
            self.base_url, "POST", "/api/messages/state", payload={"agent": "human"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        status, data = self._request_json(
            self.base_url, "POST", "/api/claims", payload={"agent": "human", "repo": "my-app"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "validation_error")

        # Sync on non-git store -> 400 sync_error
        status, data = self._request_json(self.base_url, "POST", "/api/sync", payload={})
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "sync_error")

        # 404s on missing resources
        for path in (
            "/api/messages/01ZZZZZZZZZZZZZZZZZZZZZZZZ",
            "/api/threads/01ZZZZZZZZZZZZZZZZZZZZZZZZ",
            "/api/plans/nonexistent-plan",
        ):
            status, data = self._request_json(self.base_url, "GET", path)
            self.assertEqual(status, 404)
            self.assertEqual(data["code"], "not_found")

        status, data = self._request_json(
            self.base_url,
            "POST",
            "/api/claims/01ZZZZZZZZZZZZZZZZZZZZZZZZ/release",
            payload={"agent": "human"},
        )
        self.assertEqual(status, 404)
        self.assertEqual(data["code"], "not_found")


class TestWebGitSync(unittest.TestCase, _LiveWebServerMixin):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.bare_remote = root / "remote.git"
        self.home_a = root / "machine_a"
        self.home_b = root / "machine_b"

        proc = subprocess.run(
            [_git_bin(), "init", "--bare", "-b", "main", str(self.bare_remote)],
            capture_output=True,
            text=True,
            env=_clean_git_env(),
        )
        if proc.returncode != 0:
            subprocess.run(
                [_git_bin(), "init", "--bare", str(self.bare_remote)],
                check=True,
                capture_output=True,
                text=True,
                env=_clean_git_env(),
            )

        init_git_sync(home=self.home_a, remote_url=str(self.bare_remote), branch="main")
        self.server, self.thread, self.base_url = self._start_server(
            self.home_a, node="machine-a", default_agent="human"
        )

    def tearDown(self) -> None:
        self._stop_server(self.server, self.thread)
        self._tmpdir.cleanup()

    def test_post_sync_pushes_and_pulls_across_bare_remote(self) -> None:
        # Send message via Web API on machine A
        status, sent = self._request_json(
            self.base_url,
            "POST",
            "/api/messages",
            payload={
                "from_agent": "human",
                "to": ["codex"],
                "subject": "Sync from Web UI",
                "body": "Pushing to bare remote.",
                "msg_type": "handoff",
            },
        )
        self.assertEqual(status, 201)
        msg_a_id = sent["message"]["id"]

        # Overview reports git repo with dirty changes before sync
        status, ov_before = self._request_json(self.base_url, "GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertTrue(ov_before["git"]["is_repo"])
        self.assertEqual(ov_before["git"]["remote"], str(self.bare_remote))
        self.assertEqual(ov_before["git"]["branch"], "main")
        self.assertTrue(ov_before["git"]["dirty"])

        # POST /api/sync commits and pushes to bare remote
        status, sync_res = self._request_json(self.base_url, "POST", "/api/sync", payload={})
        self.assertEqual(status, 200)
        self.assertTrue(sync_res["committed"])
        self.assertTrue(sync_res["pushed"])
        self.assertTrue(sync_res["commit_sha"])
        self.assertEqual(sync_res["branch"], "main")
        self.assertIn("summary", sync_res)

        # Machine B joins remote, replies, and pushes
        init_git_sync(home=self.home_b, remote_url=str(self.bare_remote), branch="main")
        store_b = MailStore(home=self.home_b, node="machine-b")
        reply_b = store_b.send_message(
            from_agent="codex",
            to=["human"],
            reply_to=msg_a_id,
            subject="",
            body="Received on Machine B!",
            msg_type="decision",
        )
        sync_store(home=self.home_b, node="machine-b")

        # POST /api/sync on Machine A pulls Machine B's reply
        status, pull_res = self._request_json(
            self.base_url, "POST", "/api/sync", payload={"pull_only": True}
        )
        self.assertEqual(status, 200)
        self.assertTrue(pull_res["pulled"])
        self.assertFalse(pull_res["pushed"])

        # Machine A Web API now sees the reply in the thread and clean git status
        status, thread = self._request_json(
            self.base_url,
            "GET",
            f"/api/threads/{msg_a_id}",
            params={"agent": "human"},
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in thread["messages"]], [msg_a_id, reply_b["id"]])

        status, ov_after = self._request_json(self.base_url, "GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertFalse(ov_after["git"]["dirty"])
        self.assertTrue(ov_after["git"]["commit"])


if __name__ == "__main__":
    unittest.main()
