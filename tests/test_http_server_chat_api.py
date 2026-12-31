from __future__ import annotations

import base64
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from agent_mail import __version__, team
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.http_server import create_server
from agent_mail.ids import generate_id
from agent_mail.models import Message, utc_now_iso
from agent_mail.transport import content_digest


def _raw_http(
    port: int,
    method: str,
    path: str,
    body: dict | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    req_headers = {"Host": f"127.0.0.1:{port}"}
    if headers:
        req_headers.update(headers)
    payload: bytes | None = None
    if isinstance(body, dict):
        payload = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, bytes):
        payload = body
    conn.request(method, path, body=payload, headers=req_headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, resp_headers, raw


class TestHttpServerChatApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "mailboxes.sqlite3"
        self.token = "remote-secret-token"
        self.cors = "https://chat.example.com,http://localhost:5173"
        self.server = create_server(
            self.db_path,
            host="127.0.0.1",
            port=0,
            token=self.token,
            cors_origin=self.cors,
            quiet=True,
        )
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.store_id = generate_id()
        manifest = json.dumps(
            {
                "external": True,
                "store_id": self.store_id,
                "alias": "team-remote",
                "team": True,
            }
        ).encode("utf-8")
        status, _, raw = _raw_http(
            self.port,
            "POST",
            f"/v1/stores/{self.store_id}/bootstrap",
            body=manifest,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 201, raw)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    @property
    def auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Origin": "http://localhost:5173",
        }

    def test_health_auth_and_cors_preflight(self) -> None:
        # GET /api/v1/health is accessible without token
        status, headers, raw = _raw_http(
            self.port,
            "GET",
            "/api/v1/health",
            headers={"Origin": "http://localhost:5173"},
        )
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["api_version"], "v1")
        self.assertEqual(data["mode"], "remote_server")
        self.assertTrue(data["auth_required"])
        self.assertIn("mailboxes", data["capabilities"])
        self.assertIn("events_sse", data["capabilities"])
        self.assertEqual(headers.get("access-control-allow-origin"), "http://localhost:5173")
        self.assertEqual(headers.get("vary"), "Origin")

        # OPTIONS preflight returns 204 without auth
        status, headers, _ = _raw_http(
            self.port,
            "OPTIONS",
            "/api/v1/mailboxes",
            headers={"Origin": "https://chat.example.com"},
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("access-control-allow-origin"), "https://chat.example.com")
        self.assertIn("Authorization", headers.get("access-control-allow-headers", ""))

        # Unauthenticated /api/v1/mailboxes -> 401 with WWW-Authenticate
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

    def test_mailboxes_send_reply_thread_cursor_and_views(self) -> None:
        # List mailboxes
        status, _, raw = _raw_http(self.port, "GET", "/api/v1/mailboxes", headers=self.auth_headers)
        self.assertEqual(status, 200)
        mbs = json.loads(raw)["mailboxes"]
        self.assertEqual(len(mbs), 1)
        self.assertEqual(mbs[0]["id"], self.store_id)
        self.assertEqual(mbs[0]["alias"], "team-remote")
        self.assertEqual(mbs[0]["kind"], "team")

        # Send structured JSON message
        status, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            body={
                "from_agent": "alice@team",
                "to": ["bob@team"],
                "subject": "Design review",
                "body": "Please check the new HTTP API.",
                "type": "question",
            },
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201, raw)
        m1 = json.loads(raw)["message"]
        self.assertEqual(m1["from"], "alice@team")
        self.assertEqual(m1["to"], ["bob@team"])
        self.assertTrue(m1["expects_reply"])
        self.assertEqual(m1["seq"], 1)

        # Send reply with reply_to
        status, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            body={
                "from_agent": "bob@team",
                "to": ["alice@team"],
                "body": "Looks solid!",
                "type": "note",
                "reply_to": m1["id"],
            },
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201, raw)
        m2 = json.loads(raw)["message"]
        self.assertEqual(m2["thread_id"], m1["thread_id"])
        self.assertEqual(m2["reply_to"], m1["id"])
        self.assertEqual(m2["subject"], "Re: Design review")
        self.assertEqual(m2["seq"], 2)

        # Send pre-signed raw blob via content_b64
        m3_id = generate_id()
        m3_obj = Message(
            id=m3_id,
            type="status",
            from_agent="carol@team",
            to=["alice@team"],
            subject="Blob msg",
            body="Pre-signed blob body",
            created_at=utc_now_iso(),
            node="client",
            thread_id=m3_id,
        )
        m3_raw = dump_frontmatter(m3_obj.to_frontmatter(), m3_obj.body).encode("utf-8")
        m3_digest = content_digest(m3_raw, scheme="sha256")
        status, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            body={
                "path": f"messages/{m3_id}.md",
                "content_b64": base64.b64encode(m3_raw).decode("ascii"),
                "digest": m3_digest,
            },
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201, raw)
        m3 = json.loads(raw)["message"]
        self.assertEqual(m3["id"], m3_id)
        self.assertEqual(m3["body"], "Pre-signed blob body\n")

        # List all messages (newest first)
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        listed = json.loads(raw)
        self.assertEqual([m["id"] for m in listed["messages"]], [m3_id, m2["id"], m1["id"]])
        self.assertEqual(listed["revision"], "3")
        self.assertEqual(listed["next_cursor"], m3_id)

        # Cursor `after=m1.id` returns only m3 and m2
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/messages?after={m1['id']}",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        after_listed = json.loads(raw)
        self.assertEqual([m["id"] for m in after_listed["messages"]], [m3_id, m2["id"]])

        # Search query `q` and view `sent` / `inbox` / `limit`
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/messages?q=solid",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in json.loads(raw)["messages"]], [m2["id"]])

        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/messages?agent=alice@team&view=sent",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in json.loads(raw)["messages"]], [m1["id"]])

        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/messages?limit=1",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw)["messages"]), 1)

        # Thread endpoint returns chronological ascending order
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/threads/{m1['thread_id']}",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        thread = json.loads(raw)
        self.assertEqual(thread["thread_id"], m1["thread_id"])
        self.assertEqual([m["id"] for m in thread["messages"]], [m1["id"], m2["id"]])

        # Verify legacy /v1/stores/<store_id>/head still works identically
        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/v1/stores/{self.store_id}/head",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["head"], "3")

    def test_contacts_from_directory_and_messages(self) -> None:
        # Publish a team directory profile message + a normal chat message
        profile_body = json.dumps(
            team.profile(
                "alice",
                [
                    {"name": "human", "type": "human"},
                    {"name": "codex", "type": "codex"},
                ],
            )
        )
        status, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            body={
                "from_agent": "human@alice",
                "to": ["all@all"],
                "subject": "profile:alice",
                "body": profile_body,
                "type": "note",
                "refs": [team.DIRECTORY],
            },
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201, raw)

        status, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            body={
                "from_agent": "human@alice",
                "to": ["guest@bob"],
                "subject": "Hi",
                "body": "Welcome!",
            },
            headers=self.auth_headers,
        )
        self.assertEqual(status, 201, raw)

        status, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{self.store_id}/contacts",
            headers=self.auth_headers,
        )
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        addrs = {c["address"]: c for c in data["contacts"]}
        self.assertIn("human@alice", addrs)
        self.assertEqual(addrs["human@alice"]["source"], "directory")
        self.assertIn("codex@alice", addrs)
        self.assertIn("guest@bob", addrs)
        self.assertEqual(addrs["guest@bob"]["source"], "messages")
        self.assertNotIn("all@all", addrs)

    def test_events_long_poll_and_sse(self) -> None:
        # Start a long-poll waiting for seq > 0 on store_id
        result: dict[str, object] = {}

        def _poll() -> None:
            st, hdrs, body = _raw_http(
                self.port,
                "GET",
                f"/api/v1/events?mailbox={self.store_id}&since=0&wait=5",
                headers=self.auth_headers,
            )
            result["status"] = st
            result["headers"] = hdrs
            result["body"] = json.loads(body)

        t = threading.Thread(target=_poll)
        t.start()
        time.sleep(0.15)

        # Post a message to wake up the long-poll
        st, _, _ = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.store_id}/messages",
            body={"from_agent": "human", "to": ["codex"], "body": "Wake event"},
            headers=self.auth_headers,
        )
        self.assertEqual(st, 201)
        t.join(timeout=3)
        self.assertFalse(t.is_alive())
        self.assertEqual(result["status"], 200)
        ev_body = result["body"]
        assert isinstance(ev_body, dict)
        self.assertTrue(ev_body["changed"])
        self.assertEqual(ev_body["revision"], "1")
        self.assertEqual(len(ev_body["events"]), 1)

        # SSE response via Accept: text/event-stream
        sse_headers = dict(self.auth_headers, Accept="text/event-stream")
        st, hdrs, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/events?mailbox={self.store_id}&since=0&wait=0",
            headers=sse_headers,
        )
        self.assertEqual(st, 200)
        self.assertIn("text/event-stream", hdrs.get("content-type", ""))
        self.assertEqual(hdrs.get("access-control-allow-origin"), "http://localhost:5173")
        self.assertIn("event: revision", raw)
        self.assertIn('"changed": true', raw)

        # Global events (no mailbox query param)
        st, _, raw = _raw_http(
            self.port,
            "GET",
            "/api/v1/events?since=0&wait=0",
            headers=self.auth_headers,
        )
        self.assertEqual(st, 200)
        global_ev = json.loads(raw)
        self.assertTrue(global_ev["changed"])
        self.assertEqual(global_ev["revision"], "1")

    def test_server_unified_web_ui_and_static_assets(self) -> None:
        # 1. Legacy standalone server.html island has been removed.
        static_dir = Path(__file__).resolve().parent.parent / "agent_mail" / "static"
        self.assertFalse((static_dir / "server.html").exists())

        # 2. / and /index.html serve the unified main Web bundle in server mode without auth.
        for path in ("/", "/index.html"):
            status, headers, raw = _raw_http(self.port, "GET", path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
            self.assertEqual(headers.get("cache-control"), "no-store")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            self.assertIn("window.AMAIL_SERVER_MODE = true", raw)
            self.assertIn('/static/server_adapter.js', raw)
            self.assertIn('/static/app.js', raw)
            self.assertIn('/static/app.css', raw)

            head_status, head_headers, head_raw = _raw_http(self.port, "HEAD", path)
            self.assertEqual(head_status, 200, f"HEAD {path}")
            self.assertEqual(head_headers.get("content-type"), "text/html; charset=utf-8")
            self.assertEqual(head_headers.get("cache-control"), "no-store")
            self.assertEqual(head_headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(head_raw, "")
            self.assertEqual(int(head_headers.get("content-length", "0")), len(raw.encode("utf-8")))

        # 3. Static assets under /static/ are served without auth with proper MIME types.
        for asset_path, expected_ct in (
            ("/static/app.js", "application/javascript; charset=utf-8"),
            ("/static/server_adapter.js", "application/javascript; charset=utf-8"),
            ("/static/app.css", "text/css; charset=utf-8"),
            ("/static/vendor/marked.min.js", "application/javascript; charset=utf-8"),
        ):
            status, headers, raw = _raw_http(self.port, "GET", asset_path)
            self.assertEqual(status, 200, asset_path)
            self.assertEqual(headers.get("content-type"), expected_ct)
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            self.assertGreater(len(raw), 0)

            head_status, head_headers, head_raw = _raw_http(self.port, "HEAD", asset_path)
            self.assertEqual(head_status, 200, f"HEAD {asset_path}")
            self.assertEqual(head_raw, "")
            self.assertEqual(int(head_headers.get("content-length", "0")), len(raw.encode("utf-8")))

        # 4. Path traversal and invalid static paths are rejected cleanly.
        for bad_path in (
            "/static/../http_server.py",
            "/static/%2e%2e/http_server.py",
            "/static/..",
            "/static/vendor/../../http_server.py",
            "/static/app%00.js",
            "/static/a\\b.js",
        ):
            status, _, _ = _raw_http(self.port, "GET", bad_path)
            self.assertIn(status, (403, 404), f"Expected 403/404 for {bad_path}, got {status}")
            self.assertEqual(status, 403, f"Expected 403 for traversal {bad_path}, got {status}")

        status, _, _ = _raw_http(self.port, "GET", "/static/does-not-exist.js")
        self.assertEqual(status, 404)

        # 5. Data routes still require Bearer auth.
        status, headers, _ = _raw_http(self.port, "GET", "/api/v1/mailboxes")
        self.assertEqual(status, 401)
        self.assertEqual(headers.get("www-authenticate"), "Bearer")


if __name__ == "__main__":
    unittest.main()
