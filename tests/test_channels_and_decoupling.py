"""Tests for backend-agnostic mounting, native Mail channels, and /api/v1 parity."""

from __future__ import annotations

import http.client
import json
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_mail import channels as ch
from agent_mail import mailboxes as mb
from agent_mail import team
from agent_mail.http_server import create_server
from agent_mail.http_transport import HttpSqliteTransport
from agent_mail.mailbox_api import request as mailbox_request
from agent_mail.store import MailStore, ValidationError
from agent_mail.web import AgentMailWebServer


def _raw_http(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        req_headers = {"Host": f"127.0.0.1:{port}"}
        if headers:
            req_headers.update(headers)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


def _make_forbidden_bin(dirpath: Path) -> None:
    dirpath.mkdir(parents=True, exist_ok=True)
    for name in ("git", "ssh"):
        shim = dirpath / name
        shim.write_text(f"#!/bin/sh\necho 'FORBIDDEN: {name}' >&2\nexit 99\n")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestChannelsPure(unittest.TestCase):
    def test_channel_helpers(self) -> None:
        self.assertEqual(ch.normalize_channel_name("#RTL-Sync"), "rtl-sync")
        with self.assertRaises(ValidationError):
            ch.normalize_channel_name("all", allow_default=False)
        with self.assertRaises(ValidationError):
            ch.normalize_channel_name("9bad")

        msgs = [
            {
                "id": "M0",
                "thread_id": "M0",
                "from": "human@alice",
                "to": ["all@all"],
                "refs": [team.DIRECTORY],
                "subject": "profile",
                "body": "{}",
                "created_at": "2026-12-31T00:00:00Z",
                "seq": 1,
            },
            {
                "id": "M1",
                "thread_id": "M1",
                "from": "human@alice",
                "to": ["#rtl"],
                "refs": [],
                "subject": "Timing closure",
                "body": "Let's discuss WNS",
                "created_at": "2026-12-31T00:01:00Z",
                "seq": 2,
            },
            {
                "id": "M2",
                "thread_id": "M1",
                "reply_to": "M1",
                "from": "human@bob",
                "to": ["human@alice"],
                "refs": [],
                "subject": "Re: Timing closure",
                "body": "Looks good",
                "created_at": "2026-12-31T00:02:00Z",
                "seq": 3,
            },
            {
                "id": "M3",
                "thread_id": "M3",
                "from": "human@alice",
                "to": ["all@all"],
                "refs": [],
                "subject": "Welcome",
                "body": "Public broadcast topic",
                "created_at": "2026-12-31T00:03:00Z",
                "seq": 4,
            },
        ]
        summary = {c["name"]: c for c in ch.build_channels(msgs)}
        self.assertEqual(summary["all"]["thread_count"], 1)
        self.assertEqual(summary["rtl"]["thread_count"], 1)
        self.assertEqual(summary["rtl"]["message_count"], 2)

        rtl_threads = ch.list_channel_threads(msgs, "rtl")
        self.assertEqual(len(rtl_threads), 1)
        self.assertEqual(rtl_threads[0]["thread_id"], "M1")
        self.assertEqual(rtl_threads[0]["reply_count"], 1)
        self.assertEqual(rtl_threads[0]["participants"], ["human@alice", "human@bob"])


class TestHttpServerDecoupledFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "exp.sqlite3"
        self.token = "exp-token-123"
        self.server = create_server(self.db_path, host="127.0.0.1", port=0, token=self.token, quiet=True)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def test_create_mailbox_profile_channels_notes_mark_all_read(self) -> None:
        # Health advertises decoupled capabilities
        st, _, raw = _raw_http(self.port, "GET", "/api/v1/health")
        self.assertEqual(st, 200)
        health = json.loads(raw)
        self.assertEqual(health["transport"], "http-sqlite")
        for cap in ("create_mailbox", "channels", "profile", "contact_notes", "mark_all_read"):
            self.assertIn(cap, health["capabilities"])

        # Create mailbox via API v1 (no git/store bootstrap boilerplate needed)
        st, _, raw = _raw_http(
            self.port,
            "POST",
            "/api/v1/mailboxes",
            body={"alias": "team-exp", "description": "Decoupled mail server"},
            headers=self.auth,
        )
        self.assertEqual(st, 201, raw)
        created = json.loads(raw)
        sid = created["mailbox"]["store_id"]
        self.assertEqual(created["mailbox"]["alias"], "team-exp")
        self.assertEqual(created["mailbox"]["transport"], "http-sqlite")

        # Discover works against the browser-created mailbox manifest
        disc = HttpSqliteTransport.discover(f"http://127.0.0.1:{self.port}", sid, token=self.token)
        self.assertEqual(disc["store_id"], sid)
        self.assertEqual(disc["manifest"]["alias"], "team-exp")

        # Set profile (does NOT append to events log!)
        st, _, raw = _raw_http(
            self.port,
            "PUT",
            f"/api/v1/mailboxes/{sid}/profile",
            body={"agent": "human@alice", "display_name": "Alice", "bio": "Core DE"},
            headers=self.auth,
        )
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["display_name"], "Alice")

        st, _, raw = _raw_http(self.port, "GET", f"/v1/stores/{sid}/head", headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["head"], "0")

        # Create native channel
        st, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/channels",
            body={"name": "rtl", "description": "RTL timing discussions", "created_by": "human@alice"},
            headers=self.auth,
        )
        self.assertEqual(st, 201, raw)
        self.assertEqual(json.loads(raw)["channel"]["target"], "#rtl")

        # Directory control message and [amail-invite:v1] control packet should be excluded from unread and exclude_directory=true
        st, _, _ = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/messages",
            body={
                "from_agent": "human@alice",
                "to": ["all@all"],
                "subject": "profile",
                "body": json.dumps(team.profile("alice", [{"name": "human", "type": "human"}])),
                "refs": [team.DIRECTORY],
            },
            headers=self.auth,
        )
        self.assertEqual(st, 201)
        st, _, _ = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/messages",
            body={
                "from_agent": "human@bob",
                "to": ["human@alice"],
                "subject": "[amail-invite:v1] Join room #7",
                "body": "Invite packet",
                "type": "question",
                "expects_reply": True,
            },
            headers=self.auth,
        )
        self.assertEqual(st, 201)

        # Post public topic into channel `rtl` using channel field
        st, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/messages",
            body={
                "from_agent": "human@alice",
                "channel": "rtl",
                "subject": "WNS check",
                "body": "Please review block A",
                "type": "question",
            },
            headers=self.auth,
        )
        self.assertEqual(st, 201, raw)
        topic_msg = json.loads(raw)["message"]
        self.assertEqual(topic_msg["to"], ["#rtl"])

        # Reply without specifying `to` stays inside `#rtl`
        st, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/messages",
            body={
                "from_agent": "human@bob",
                "reply_to": topic_msg["id"],
                "body": "I will check today.",
                "type": "note",
            },
            headers=self.auth,
        )
        self.assertEqual(st, 201, raw)
        reply_msg = json.loads(raw)["message"]
        self.assertEqual(reply_msg["to"], ["#rtl"])
        self.assertEqual(reply_msg["thread_id"], topic_msg["id"])

        # Post direct message
        st, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/messages",
            body={
                "from_agent": "human@bob",
                "to": ["human@alice"],
                "subject": "1:1 Ping",
                "body": "Direct mail body",
            },
            headers=self.auth,
        )
        self.assertEqual(st, 201, raw)
        dm_msg = json.loads(raw)["message"]

        # Channel listing & threads endpoint
        st, _, raw = _raw_http(self.port, "GET", f"/api/v1/mailboxes/{sid}/channels", headers=self.auth)
        self.assertEqual(st, 200)
        chs = {c["name"]: c for c in json.loads(raw)["channels"]}
        self.assertEqual(chs["rtl"]["thread_count"], 1)
        self.assertEqual(chs["rtl"]["message_count"], 2)

        st, _, raw = _raw_http(self.port, "GET", f"/api/v1/mailboxes/{sid}/channels/rtl/threads", headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["count"], 1)

        # Contact note upsert + read + delete
        st, _, raw = _raw_http(
            self.port,
            "PUT",
            f"/api/v1/mailboxes/{sid}/contacts/human%40bob/note",
            body={"agent": "human@alice", "alias": "Bob同学", "note": "RTL owner"},
            headers=self.auth,
        )
        self.assertEqual(st, 200, raw)
        st, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{sid}/contacts?agent=human%40alice",
            headers=self.auth,
        )
        self.assertEqual(st, 200)
        contacts_data = json.loads(raw)
        bob_c = next(c for c in contacts_data["contacts"] if c["address"] == "human@bob")
        self.assertEqual(bob_c["local_alias"], "Bob同学")
        alice_c = next(c for c in contacts_data["contacts"] if c["address"] == "human@alice")
        self.assertEqual(alice_c["display_name"], "Alice")

        st, _, raw = _raw_http(
            self.port,
            "PUT",
            f"/api/v1/mailboxes/{sid}/contacts/human%40bob/note",
            body={"agent": "human@alice", "alias": "", "note": ""},
            headers=self.auth,
        )
        self.assertTrue(json.loads(raw)["deleted"])

        # Exclude directory noise + unread filter + archive state + mark-all-read
        st, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{sid}/messages?agent=human%40alice&exclude_directory=true",
            headers=self.auth,
        )
        self.assertEqual(json.loads(raw)["total"], 3)

        st, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/messages/{dm_msg['id']}/state",
            body={"agent": "human@alice", "action": "archive"},
            headers=self.auth,
        )
        self.assertEqual(st, 200)
        st, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{sid}/messages?agent=human%40alice&view=archived",
            headers=self.auth,
        )
        self.assertEqual([m["id"] for m in json.loads(raw)["messages"]], [dm_msg["id"]])

        st, _, raw = _raw_http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{sid}/mark-all-read",
            body={"agent": "human@alice"},
            headers=self.auth,
        )
        self.assertEqual(st, 200)
        self.assertGreaterEqual(json.loads(raw)["updated"], 1)

        st, _, raw = _raw_http(
            self.port,
            "GET",
            f"/api/v1/mailboxes/{sid}/messages?agent=human%40alice&unread=true",
            headers=self.auth,
        )
        self.assertEqual(json.loads(raw)["total"], 0)

        # Incremental events pull (6 total appended: profile, invite, topic, reply, dm)
        st, _, raw = _raw_http(self.port, "GET", f"/api/v1/events?mailbox={sid}&since=3&wait=0", headers=self.auth)
        self.assertEqual(st, 200)
        ev = json.loads(raw)
        self.assertTrue(ev["changed"])
        self.assertEqual(len(ev["events"]), 2)

        # Option A: GET / serves the unified 2-row Web UI bundle with server_adapter.js (standalone server.html deleted)
        static_dir = Path(__file__).resolve().parent.parent / "agent_mail" / "static"
        self.assertFalse((static_dir / "server.html").exists())
        st, _, html = _raw_http(self.port, "GET", "/")
        self.assertEqual(st, 200)
        for marker in ("window.AMAIL_SERVER_MODE = true", "/static/server_adapter.js", "mail-channels-pane", "ch-new-btn", "menu-mark-all-read"):
            self.assertIn(marker, html)
        st, _, adapter_js = _raw_http(self.port, "GET", "/static/server_adapter.js")
        self.assertEqual(st, 200)
        for marker in ("/api/v1/mailboxes", "/channels", "/profile", "/mark-all-read", "modal-server-create-mailbox"):
            self.assertIn(marker, adapter_js)


class TestDualBackendMountAndWebV1Parity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.forbidden_bin = self.root / "bin"
        _make_forbidden_bin(self.forbidden_bin)
        self.server = create_server(self.root / "srv.sqlite3", host="127.0.0.1", port=0, token="tok", quiet=True)
        self.srv_url = f"http://127.0.0.1:{self.server.server_port}"
        self.srv_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.srv_thread.join(timeout=2)
        self._tmp.cleanup()

    def test_graphical_http_mount_channels_and_v1_parity_zero_git(self) -> None:
        home_alice = self.root / "alice"
        home_bob = self.root / "bob"
        for h in (home_alice, home_bob):
            (h / ".agent_mail").mkdir(parents=True)

        env_base = {
            "PATH": f"{self.forbidden_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "AMAIL_TEST_TOK": "tok",
        }
        with patch.object(Path, "home", return_value=home_alice), patch.dict(os.environ, env_base, clear=False):
            internal = MailStore(home=home_alice / ".agent_mail", node="local")
            internal.init()
            srv_ns = SimpleNamespace(store=internal, default_agent="human")
            # Bootstrap HTTP+SQLite store via mailbox_api (zero git/ssh/github)
            mounted = mailbox_request(
                srv_ns,
                {
                    "action": "mount",
                    "transport_kind": "http-sqlite",
                    "endpoint": self.srv_url,
                    "token": "AMAIL_TEST_TOK",
                    "bootstrap": True,
                    "alias": "lab",
                    "username": "alice",
                    "display_name": "Alice Lab",
                    "bio": "Lead",
                    "observe": False,
                },
                "POST",
            )
            sid = mounted["store_id"]
            self.assertEqual(mounted["delivery"], "verified")

            # GET /api/mailboxes exposes transport metadata & hides GitHub hub
            listed = mailbox_request(srv_ns, {}, "GET")
            row = listed["boxes"][0]
            self.assertEqual(row["transport_kind"], "http-sqlite")
            self.assertEqual(row["endpoint"], self.srv_url)
            self.assertFalse(row["supports_github_hub"])
            self.assertTrue(row["supports_channels"])
            self.assertEqual(row["display_name"], "Alice Lab")

            # Hub settings must be rejected cleanly on http-sqlite mailboxes
            with self.assertRaises(ValidationError):
                mailbox_request(srv_ns, {"action": "hub-settings", "store_id": sid, "identity": "human@alice"}, "POST")

            # Create native signed channel (#rtl) & send a topic message
            ch_res = mailbox_request(
                srv_ns,
                {"action": "create-channel", "store_id": sid, "identity": "human@alice", "name": "rtl"},
                "POST",
            )
            self.assertEqual(ch_res["delivery"], "verified")
            sent = mailbox_request(
                srv_ns,
                {
                    "action": "send",
                    "store_id": sid,
                    "identity": "human@alice",
                    "from_agent": "human@alice",
                    "to": "#rtl",
                    "subject": "Clock gate review",
                    "body": "Public channel thread via signed mail",
                    "type": "note",
                },
                "POST",
            )
            self.assertEqual(sent["delivery"], "verified")

            # Verify /api/v1 parity on AgentMailWebServer
            web = AgentMailWebServer(("127.0.0.1", 0), store=internal, default_agent="human", quiet=True)
            web_thread = threading.Thread(target=web.serve_forever, daemon=True)
            web_thread.start()
            try:
                wp = web.server_port
                st, _, raw = _raw_http(wp, "GET", "/api/v1/health")
                self.assertEqual(st, 200)
                h = json.loads(raw)
                self.assertEqual(h["mode"], "local_gateway")
                self.assertIn("channels", h["capabilities"])
                self.assertIn("profile", h["capabilities"])

                st, _, raw = _raw_http(wp, "GET", "/api/v1/mailboxes")
                mbs = {m["alias"]: m for m in json.loads(raw)["mailboxes"]}
                self.assertEqual(mbs["lab"]["transport"], "http-sqlite")
                self.assertEqual(mbs["lab"]["endpoint"], self.srv_url)
                self.assertFalse(mbs["lab"]["supports_github_hub"])

                st, _, raw = _raw_http(wp, "GET", "/api/v1/mailboxes/lab/channels")
                chs = {c["name"]: c for c in json.loads(raw)["channels"]}
                self.assertEqual(chs["rtl"]["thread_count"], 1)

                st, _, raw = _raw_http(wp, "GET", "/api/v1/mailboxes/lab/channels/rtl/threads")
                self.assertEqual(json.loads(raw)["count"], 1)

                st, _, raw = _raw_http(wp, "GET", "/api/v1/mailboxes/lab/profile")
                self.assertEqual(json.loads(raw)["display_name"], "Alice Lab")
                st, _, raw = _raw_http(
                    wp,
                    "PUT",
                    "/api/v1/mailboxes/lab/profile",
                    body={"display_name": "Alice V2", "bio": "Updated"},
                )
                self.assertEqual(st, 200, raw)
                self.assertEqual(json.loads(raw)["display_name"], "Alice V2")
            finally:
                web.shutdown()
                web.server_close()
                web_thread.join(timeout=2)

        # Bob discovers & mounts same store via mailbox_api (zero Git/GitHub/SSH)
        with patch.object(Path, "home", return_value=home_bob), patch.dict(os.environ, env_base, clear=False):
            internal_bob = MailStore(home=home_bob / ".agent_mail", node="local")
            internal_bob.init()
            bob_ns = SimpleNamespace(store=internal_bob, default_agent="human")
            disc = mailbox_request(
                bob_ns,
                {
                    "action": "discover",
                    "transport_kind": "http-sqlite",
                    "endpoint": self.srv_url,
                    "store_id": sid,
                    "token": "AMAIL_TEST_TOK",
                },
                "POST",
            )
            self.assertEqual(disc["store_id"], sid)
            bob_mount = mailbox_request(
                bob_ns,
                {
                    "action": "mount",
                    "transport_kind": "http-sqlite",
                    "endpoint": self.srv_url,
                    "store_id": sid,
                    "token": "AMAIL_TEST_TOK",
                    "alias": "lab",
                    "username": "bob",
                    "display_name": "Bob",
                    "observe": False,
                },
                "POST",
            )
            self.assertEqual(bob_mount["delivery"], "verified")
            self.assertEqual(bob_mount["sync"]["unsigned"], 0)
            bob_chs = mailbox_request(bob_ns, {"action": "channels", "store_id": sid}, "POST")
            names = {c["name"] for c in bob_chs["channels"]}
            self.assertIn("rtl", names)


if __name__ == "__main__":
    unittest.main()
