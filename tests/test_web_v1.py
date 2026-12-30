from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail.store import MailStore
from agent_mail.web import AgentMailWebServer


def _raw_http(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    req_headers = {"Host": f"127.0.0.1:{port}"}
    if headers:
        req_headers.update(headers)
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=req_headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, resp_headers, raw


class TestWebV1Protocol(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name).resolve()
        self.home_patch = patch.object(Path, "home", return_value=self.tmp_home)
        self.home_patch.start()
        self.env_patch = patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("AGENT_MAIL_CONFIG_DIR", None)
        os.environ.pop("AGENT_MAIL_HOME", None)

        self.store = MailStore(home=self.tmp_home / ".agent_mail", node="mac-v1")
        self.store.init()
        self.store.register_agent("codex", role="Dev")

        # Mount an external writable mailbox for cross-mailbox /api/v1 tests
        self.ext_box = mb.bind(
            "partner",
            "org/partner-mail",
            "112233",
            "alice",
            ["bob"],
        )

        self.token = "secret-v1-token"
        self.cors = "http://localhost:5173"
        self.server = AgentMailWebServer(
            ("127.0.0.1", 0),
            store=self.store,
            default_agent="human",
            quiet=True,
            api_token=self.token,
            cors_origin=self.cors,
        )
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.env_patch.stop()
        self.home_patch.stop()
        self._tmp.cleanup()

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Origin": self.cors}

    def test_health_auth_and_cors_preflight(self) -> None:
        # Health is accessible without token and reports auth_required=True
        status, headers, raw = _raw_http(self.port, "GET", "/api/v1/health", headers={"Origin": self.cors})
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["api_version"], "v1")
        self.assertTrue(data["auth_required"])
        self.assertIn("events_sse", data["capabilities"])
        self.assertEqual(headers.get("access-control-allow-origin"), self.cors)

        # OPTIONS preflight returns 204 with CORS headers
        status, headers, _ = _raw_http(
            self.port,
            "OPTIONS",
            "/api/v1/mailboxes",
            headers={"Origin": self.cors},
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("access-control-allow-origin"), self.cors)
        self.assertIn("Authorization", headers.get("access-control-allow-headers", ""))

        # Unauthenticated /api/v1/mailboxes -> 401
        status, headers, _ = _raw_http(self.port, "GET", "/api/v1/mailboxes")
        self.assertEqual(status, 401)
        self.assertEqual(headers.get("www-authenticate"), "Bearer")

        # Wrong token -> 401
        status, _, _ = _raw_http(
            self.port,
            "GET",
            "/api/v1/mailboxes",
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(status, 401)

    def test_internal_and_external_mailbox_full_lifecycle(self) -> None:
        # List mailboxes
        status, _, raw = _raw_http(self.port, "GET", "/api/v1/mailboxes", headers=self.auth_headers)
        self.assertEqual(status, 200)
        mbs = json.loads(raw)["mailboxes"]
        aliases = {m["alias"] for m in mbs}
        self.assertIn("internal", aliases)
        self.assertIn("partner", aliases)

        # Send two internal messages and verify `after` cursor
        status, _, raw = _raw_http(
            self.port,
            "POST",
            "/api/v1/mailboxes/internal/messages",
            body={"from_agent": "codex", "to": ["human"], "subject": "Msg 1", "body": "First body", "type": "note"},
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201)
        m1 = json.loads(raw)["message"]

        time.sleep(0.02)
        status, _, raw = _raw_http(
            self.port,
            "POST",
            "/api/v1/mailboxes/internal/messages",
            body={
                "from_agent": "human",
                "to": ["codex"],
                "subject": "Re: Msg 1",
                "body": "Second reply",
                "type": "note",
                "reply_to": m1["id"],
            },
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201)
        m2 = json.loads(raw)["message"]
        self.assertEqual(m2["thread_id"], m1["thread_id"])

        # Query with `after=m1.id` returns only m2
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/internal/messages?after={m1['id']}",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        listed = json.loads(raw)
        self.assertEqual([m["id"] for m in listed["messages"]], [m2["id"]])

        # Thread fetch
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/internal/threads/{m1['thread_id']}",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        thread = json.loads(raw)
        self.assertEqual(len(thread["messages"]), 2)

        # State transitions: read -> unread -> archive -> unarchive -> ack
        for action in ("read", "unread", "archive", "unarchive", "ack"):
            status, _, raw = _raw_http(
                self.port,
                "POST",
                f"/api/v1/mailboxes/internal/messages/{m1['id']}/state",
                body={"action": action, "agent": "human"},
                headers=self.auth_headers,
            )
            self.assertEqual(status, 200, f"action={action} failed: {raw}")

        # Availability command is blocked on /api/v1
        status, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/v1/mailboxes/internal/messages",
            body={"from_agent": "human", "availability_command": "/afk:on"},
            headers=self.auth_headers,
        )
        self.assertEqual(status, 403)

        # External mailbox send by alias + read by store_id
        status, _, raw = _raw_http(
            self.port,
            "POST",
            "/api/v1/mailboxes/partner/messages",
            body={"to": "bob", "subject": "Hello Bob", "body": "External message"},
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201)
        ext_msg = json.loads(raw)["message"]

        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.ext_box['store_id']}/messages",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        ext_msgs = json.loads(raw)["messages"]
        self.assertEqual(len(ext_msgs), 1)
        self.assertEqual(ext_msgs[0]["id"], ext_msg["id"])

    def test_contacts_and_notes_via_v1(self) -> None:
        # PUT note on internal contact
        status, _, raw = _raw_http(
            self.port,
            "PUT",
            "/api/v1/mailboxes/internal/contacts/codex/note",
            body={"alias": "Codex-Dev", "note": "Local note via v1"},
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["alias"], "Codex-Dev")

        # GET contacts reflects the note
        status, _, raw = _raw_http(
            self.port,
            "GET",
            "/api/v1/mailboxes/internal/contacts",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        data = json.loads(raw)
        codex_entry = next(c for c in data["contacts"] if c["agent_id"] == "codex")
        self.assertEqual(codex_entry["local_alias"], "Codex-Dev")
        self.assertEqual(codex_entry["local_note"], "Local note via v1")

        # PUT note on external contact
        status, _, raw = _raw_http(
            self.port,
            "PUT",
            "/api/v1/mailboxes/partner/contacts/bob/note",
            body={"alias": "Bob外协", "note": "周三同步"},
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        status, _, raw = _raw_http(
            self.port,
            "GET",
            "/api/v1/mailboxes/partner/contacts",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        bob = next(c for c in json.loads(raw)["contacts"] if c["address"] == "bob")
        self.assertEqual(bob["local_alias"], "Bob外协")

    def test_events_long_poll_and_sse(self) -> None:
        # Get initial revision
        status, _, raw = _raw_http(self.port, "GET", "/api/v1/events", headers=self.auth_headers)
        self.assertEqual(status, 200)
        initial_rev = json.loads(raw)["revision"]

        # Trigger a mutation in background while long-polling
        def _mutate_later() -> None:
            time.sleep(0.15)
            self.store.send_message("codex", ["human"], "Wakeup", "Event trigger")

        t = threading.Thread(target=_mutate_later, daemon=True)
        t.start()
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/events?since={initial_rev}&wait=3",
            headers=self.auth_headers,
        )
        t.join(timeout=2)
        self.assertEqual(status, 200)
        ev = json.loads(raw)
        self.assertTrue(ev["changed"])
        self.assertNotEqual(ev["revision"], initial_rev)

        # SSE response format
        sse_headers = {**self.auth_headers, "Accept": "text/event-stream"}
        status, headers, raw = _raw_http(self.port, "GET", "/api/v1/events", headers=sse_headers)
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("content-type", ""))
        self.assertIn("event: revision", raw)
        self.assertIn("data: ", raw)


if __name__ == "__main__":
    unittest.main()
