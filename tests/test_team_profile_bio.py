from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_mail import cli, contact_notes, mailboxes as mb, team, team_client
from agent_mail.exchange import Exchange
from agent_mail.http_server import create_server
from agent_mail.models import Message, utc_now_iso
from agent_mail.store import MailStore, ValidationError
from agent_mail.web import AgentMailWebServer


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"}
    if headers:
        req_headers.update(headers)
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=req_headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    conn.close()
    return resp.status, json.loads(raw) if raw else {}


class TestTeamProfileSchemaAndCompat(unittest.TestCase):
    def test_profile_validation_and_omits_empty_fields(self) -> None:
        plain = team.profile("alice", [{"name": "human", "type": "human"}])
        self.assertNotIn("display_name", plain)
        self.assertNotIn("bio", plain)

        rich = team.profile(
            "alice",
            [{"name": "human", "type": "human"}],
            display_name="  张宇驰  ",
            bio="  Core DE / DTE & amail  ",
        )
        self.assertEqual(rich["display_name"], "张宇驰")
        self.assertEqual(rich["bio"], "Core DE / DTE & amail")

        with self.assertRaises(ValidationError):
            team.profile("alice", [{"name": "human", "type": "human"}], display_name="a" * 61)
        with self.assertRaises(ValidationError):
            team.profile("alice", [{"name": "human", "type": "human"}], bio="b" * 201)
        with self.assertRaises(ValidationError):
            team.profile("alice", [{"name": "human", "type": "human"}], display_name="bad\nname")
        with self.assertRaises(ValidationError):
            team.profile("alice", [{"name": "human", "type": "human"}], bio=123)  # type: ignore[arg-type]

    def test_backward_compat_legacy_profile_without_display_name_or_bio(self) -> None:
        legacy_payload = {
            "kind": "profile",
            "username": "legacyuser",
            "agents": [{"name": "human", "type": "human", "capabilities": [], "enabled": True}],
        }
        msg = Message(
            id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
            type="note",
            from_agent="human@legacyuser",
            to=["all@all"],
            subject="新成员加入 · legacyuser",
            body=json.dumps(legacy_payload),
            created_at=utc_now_iso(),
            node="local",
            thread_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
            refs=[team.DIRECTORY],
        )
        users, groups = team.directory([msg])
        self.assertEqual(groups, {})
        self.assertIn("legacyuser", users)
        self.assertNotIn("display_name", users["legacyuser"])
        self.assertNotIn("bio", users["legacyuser"])

        viewed = team.view({"me": "human@legacyuser", "peers": []}, None, roster=(users, groups))
        self.assertEqual(len(viewed["members"]), 1)
        member = viewed["members"][0]
        self.assertEqual(member["username"], "legacyuser")
        self.assertEqual(member["display_name"], "")
        self.assertEqual(member["bio"], "")


class TestTeamProfileRoundTripAPIAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._window_patch = patch("agent_mail.publish.WINDOW", 0)
        self._window_patch.start()
        self.addCleanup(self._window_patch.stop)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.home_one = self.root / "one"
        self.home_two = self.root / "two"
        self.repo = self.root / "team.git"
        subprocess.check_call(["git", "init", "--bare", "-q", str(self.repo)])

        prev_init = Exchange.__init__

        def local_exchange(ex, *args):
            prev_init(ex, *args)
            ex.url = str(self.repo)

        self._patches = [
            patch.dict(os.environ, {"HOME": str(self.home_one), "AGENT_MAIL_HOME": ""}, clear=False),
            patch.object(Exchange, "__init__", local_exchange),
            patch("agent_mail.exchange.private"),
            patch.object(team_client, "github_user", return_value="alice"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        team_client.mount(
            "teamone",
            "org/sample",
            "120",
            "alice",
            create=True,
            agents=[{"name": "bot", "type": "custom"}],
            local=["bot"],
            display_name="张宇驰",
            bio="Core DE / DTE & amail",
        )
        self.box = mb.get("teamone")
        self.store = mb.open_box(self.box)

    def test_signed_profile_round_trip_and_second_device_preserves_bio(self) -> None:
        users, _ = team.directory(self.store._iter_messages())
        self.assertEqual(users["alice"]["display_name"], "张宇驰")
        self.assertEqual(users["alice"]["bio"], "Core DE / DTE & amail")

        viewed = team.view(self.box, self.store)
        self.assertEqual(viewed["members"][0]["display_name"], "张宇驰")
        self.assertEqual(viewed["members"][0]["bio"], "Core DE / DTE & amail")

        # Update only bio; display_name is preserved
        res = team_client.update_profile(self.box, bio="Core DE / Arch & amail")
        self.assertEqual(res["display_name"], "张宇驰")
        self.assertEqual(res["bio"], "Core DE / Arch & amail")
        self.assertIn(res["delivery"], ("verified", "pending"))

        # Second device mounts observe=True and sees the signed profile
        with patch.dict(os.environ, {"HOME": str(self.home_two)}):
            team_client.mount(
                "teamtwo",
                "org/sample",
                "120",
                "alice",
                self.box["store_id"],
                observe=True,
            )
            box_two = mb.get("teamtwo")
            self.assertEqual(box_two.get("display_name"), "张宇驰")
            self.assertEqual(box_two.get("bio"), "Core DE / Arch & amail")
            view_two = team.view(box_two, mb.open_box(box_two))
            self.assertEqual(view_two["members"][0]["display_name"], "张宇驰")
            self.assertEqual(view_two["members"][0]["bio"], "Core DE / Arch & amail")

    def test_web_mailboxes_api_update_profile_and_permissions(self) -> None:
        internal = MailStore(home=self.home_one / ".agent_mail", node="mac-test")
        internal.init()
        server = AgentMailWebServer(("127.0.0.1", 0), store=internal, default_agent="human", quiet=True)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        # GET /api/mailboxes exposes display_name & bio on mailbox and members
        status, data = _http_json(port, "GET", "/api/mailboxes")
        self.assertEqual(status, 200)
        box_row = next(b for b in data["boxes"] if b["store_id"] == self.box["store_id"])
        self.assertEqual(box_row["display_name"], "张宇驰")
        self.assertEqual(box_row["bio"], "Core DE / DTE & amail")
        self.assertEqual(box_row["members"][0]["display_name"], "张宇驰")
        self.assertEqual(box_row["members"][0]["bio"], "Core DE / DTE & amail")

        # Layer a private local contact note on top
        contact_notes.set_note(self.box["store_id"], "human@alice", alias="我自己", note="主号")

        # Non-owner identity (bot@alice) is rejected
        status, err = _http_json(
            port,
            "POST",
            "/api/mailboxes",
            body={
                "action": "update-profile",
                "store_id": self.box["store_id"],
                "identity": "bot@alice",
                "display_name": "Evil",
            },
            headers={"X-Amail": "mailboxes"},
        )
        self.assertEqual(status, 400)
        self.assertIn("所有者", err.get("error", ""))

        # Owner update succeeds
        status, updated = _http_json(
            port,
            "POST",
            "/api/mailboxes",
            body={
                "action": "update-profile",
                "store_id": self.box["store_id"],
                "identity": "human@alice",
                "display_name": "Marinus",
                "bio": "DTE & AgentMail",
            },
            headers={"X-Amail": "mailboxes"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["display_name"], "Marinus")
        self.assertEqual(updated["bio"], "DTE & AgentMail")

        # GET /api/v1/mailboxes/<mailbox>/contacts exposes both published profile and local note
        status, v1_contacts = _http_json(
            port, "GET", f"/api/v1/mailboxes/{self.box['alias']}/contacts"
        )
        self.assertEqual(status, 200)
        self.assertEqual(v1_contacts["members"][0]["display_name"], "Marinus")
        self.assertEqual(v1_contacts["members"][0]["bio"], "DTE & AgentMail")
        human_contact = next(c for c in v1_contacts["contacts"] if c["address"] == "human@alice")
        self.assertEqual(human_contact["display_name"], "Marinus")
        self.assertEqual(human_contact["bio"], "DTE & AgentMail")
        self.assertEqual(human_contact["local_alias"], "我自己")
        self.assertEqual(human_contact["local_note"], "主号")

        # observe=True rejects update-profile
        mb.update("teamone", observe=True)
        status, err = _http_json(
            port,
            "POST",
            "/api/mailboxes",
            body={
                "action": "update-profile",
                "store_id": self.box["store_id"],
                "identity": "human@alice",
                "display_name": "Blocked",
            },
            headers={"X-Amail": "mailboxes"},
        )
        self.assertEqual(status, 400)
        self.assertIn("所有者", err.get("error", ""))

    def test_cli_team_profile_read_and_update(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["team", "profile", "teamone"])
        self.assertEqual(rc, 0)
        shown = json.loads(buf.getvalue())
        self.assertEqual(shown["username"], "alice")
        self.assertEqual(shown["display_name"], "张宇驰")
        self.assertEqual(shown["bio"], "Core DE / DTE & amail")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(
                [
                    "team",
                    "profile",
                    "teamone",
                    "--display-name",
                    "Alice Zhang",
                    "--bio",
                    "RTL & Formal",
                ]
            )
        self.assertEqual(rc, 0)
        updated = json.loads(buf.getvalue())
        self.assertEqual(updated["display_name"], "Alice Zhang")
        self.assertEqual(updated["bio"], "RTL & Formal")

        # Clearing display_name back to empty string succeeds and updates directory
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["team", "profile", "teamone", "--display-name", ""])
        self.assertEqual(rc, 0)
        cleared = json.loads(buf.getvalue())
        self.assertEqual(cleared["display_name"], "")
        self.assertEqual(cleared["bio"], "RTL & Formal")
        users, _ = team.directory(self.store._iter_messages())
        self.assertNotIn("display_name", users["alice"])
        self.assertEqual(users["alice"]["bio"], "RTL & Formal")


class TestHttpServerV1ContactsProfile(unittest.TestCase):
    def test_http_server_v1_contacts_exposes_display_name_and_bio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(
                Path(tmp) / "mailboxes.sqlite3",
                host="127.0.0.1",
                port=0,
                quiet=True,
            )
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                store_id = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
                manifest = json.dumps(
                    {
                        "store_id": store_id,
                        "external": True,
                        "repository": "http-sqlite/team",
                        "repository_id": "1001",
                        "addressing": team.MODE,
                        "team": True,
                    }
                ).encode("utf-8")
                server.db.bootstrap(store_id, manifest)

                prof = team.profile(
                    "alice",
                    [
                        {"name": "human", "type": "human"},
                        {"name": "codex", "type": "codex-desktop"},
                    ],
                    display_name="张宇驰",
                    bio="Core DE / DTE & amail",
                )
                status, _ = _http_json(
                    port,
                    "POST",
                    f"/api/v1/mailboxes/{store_id}/messages",
                    body={
                        "from_agent": "human@alice",
                        "to": ["all@all"],
                        "subject": "新成员加入 · alice",
                        "body": json.dumps(prof, ensure_ascii=False),
                        "type": "note",
                        "refs": [team.DIRECTORY],
                    },
                )
                self.assertEqual(status, 201)

                status, data = _http_json(port, "GET", f"/api/v1/mailboxes/{store_id}/contacts")
                self.assertEqual(status, 200)
                self.assertEqual(data["members"][0]["username"], "alice")
                self.assertEqual(data["members"][0]["display_name"], "张宇驰")
                self.assertEqual(data["members"][0]["bio"], "Core DE / DTE & amail")
                by_addr = {c["address"]: c for c in data["contacts"]}
                self.assertEqual(by_addr["human@alice"]["display_name"], "张宇驰")
                self.assertEqual(by_addr["human@alice"]["bio"], "Core DE / DTE & amail")
                self.assertEqual(by_addr["codex@alice"]["display_name"], "张宇驰")
                self.assertEqual(by_addr["codex@alice"]["bio"], "Core DE / DTE & amail")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
