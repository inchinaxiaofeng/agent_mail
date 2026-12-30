"""Real E2E verification for non-Git HTTP+SQLite CLI + amail server + amail-web."""

from __future__ import annotations

import http.client
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail.ids import generate_id
from agent_mail.store import MailStore
from agent_mail.web import AgentMailWebServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_forbidden_bin(dirpath: Path) -> None:
    """Place failing git/ssh shims in dirpath to prove zero Git/SSH invocation."""
    dirpath.mkdir(parents=True, exist_ok=True)
    for name in ("git", "ssh"):
        shim = dirpath / name
        shim.write_text(f"#!/bin/sh\necho 'FORBIDDEN: {name} must not be called' >&2\nexit 99\n")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_cli(
    args: list[str],
    *,
    home: Path,
    extra_env: dict[str, str],
    forbidden_bin: Path,
) -> dict:
    env = {
        "PATH": f"{forbidden_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(home),
        "AGENT_MAIL_HOME": str(home / ".agent_mail"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "PYTHONPATH": str(REPO_ROOT),
        **extra_env,
    }
    proc = subprocess.run(
        [sys.executable, "-m", "agent_mail.cli", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"CLI failed (rc={proc.returncode}): amail {' '.join(args)}\n"
            f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        )
    out = proc.stdout.strip()
    return json.loads(out) if out else {}


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    *,
    mailbox_hdr: bool = False,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        headers = {
            "Host": f"127.0.0.1:{port}",
            "Origin": f"http://127.0.0.1:{port}",
        }
        raw = None
        if mailbox_hdr:
            headers["X-Amail"] = "mailboxes"
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        return resp.status, json.loads(data) if data else {}
    finally:
        conn.close()


class TestHttpE2ECliAndWeb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.forbidden_bin = self.root / "forbidden_bin"
        _make_forbidden_bin(self.forbidden_bin)

        self.db_path = self.root / "server" / "mailboxes.sqlite3"
        self.token = "intranet-secret-token-e2e"
        self.store_id = generate_id()

        self.home_alice = self.root / "home_alice"
        self.home_bob = self.root / "home_bob"
        self.home_carol = self.root / "home_carol"
        for h in (self.home_alice, self.home_bob, self.home_carol):
            h.mkdir(mode=0o700)

        # Start real `amail server` subprocess on an ephemeral localhost port.
        srv_env = {
            "PATH": f"{self.forbidden_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.root / "server"),
            "PYTHONPATH": str(REPO_ROOT),
        }
        (self.root / "server").mkdir(parents=True, exist_ok=True)
        self.server_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agent_mail.cli",
                "server",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--db",
                str(self.db_path),
                "--token",
                self.token,
            ],
            cwd=str(REPO_ROOT),
            env=srv_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self._stop_server_proc)
        assert self.server_proc.stdout is not None
        ready_line = self.server_proc.stdout.readline().strip()
        self.assertTrue(ready_line, "amail server failed to print listening JSON")
        ready = json.loads(ready_line)
        self.endpoint = ready["listening"]
        self.assertTrue(self.endpoint.startswith("http://127.0.0.1:"))

    def _stop_server_proc(self):
        if self.server_proc.poll() is None:
            self.server_proc.terminate()
            try:
                self.server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server_proc.kill()
                self.server_proc.wait(timeout=5)
        for stream in (self.server_proc.stdout, self.server_proc.stderr):
            if stream is not None:
                stream.close()

    def test_full_non_git_cli_and_web_e2e(self):
        env_tok = {"AMAIL_E2E_TOKEN": self.token}

        # 1. Alice bootstraps & mounts team1 via real CLI (no Git, no GitHub, no SSH).
        alice_mount = _run_cli(
            [
                "team",
                "mount",
                "team1",
                "--endpoint",
                self.endpoint,
                "--store-id",
                self.store_id,
                "--username",
                "alice",
                "--token",
                "AMAIL_E2E_TOKEN",
                "--bootstrap",
                "--agent",
                "agy=antigravity",
                "--local",
                "agy",
            ],
            home=self.home_alice,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(alice_mount["alias"], "team1")
        self.assertEqual(alice_mount["store_id"], self.store_id)
        self.assertEqual(alice_mount["delivery"], "verified")
        self.assertTrue(alice_mount["introduction"])

        # Verify mailboxes.json stores http-sqlite transport with auth_ref (no raw secret).
        alice_cfg = json.loads(
            (self.home_alice / ".config/agent-mail/mailboxes.json").read_text()
        )
        self.assertEqual(
            alice_cfg["team1"]["transport"],
            {
                "kind": "http-sqlite",
                "endpoint": self.endpoint,
                "auth_ref": "AMAIL_E2E_TOKEN",
            },
        )

        # 2. Bob discovers & mounts team1 via real CLI.
        discovered = _run_cli(
            [
                "team",
                "discover",
                self.endpoint,
                "--store-id",
                self.store_id,
                "--token",
                "AMAIL_E2E_TOKEN",
            ],
            home=self.home_bob,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(discovered["transport"], "http-sqlite")
        self.assertEqual(discovered["store_id"], self.store_id)
        self.assertEqual(discovered["endpoint"], self.endpoint)
        self.assertEqual(discovered["manifest"]["store_id"], self.store_id)

        bob_mount = _run_cli(
            [
                "team",
                "mount",
                "team1",
                "--endpoint",
                self.endpoint,
                "--store-id",
                self.store_id,
                "--username",
                "bob",
                "--token",
                "AMAIL_E2E_TOKEN",
                "--join",
                "auto",
                "--agent",
                "agy=antigravity",
                "--local",
                "agy",
            ],
            home=self.home_bob,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(bob_mount["delivery"], "verified")
        self.assertFalse(bob_mount["observe"])

        # Carol mounts with --observe (read-only, no profile announcement).
        carol_mount = _run_cli(
            [
                "team",
                "mount",
                "team1",
                "--endpoint",
                self.endpoint,
                "--store-id",
                self.store_id,
                "--username",
                "carol",
                "--token",
                "AMAIL_E2E_TOKEN",
                "--observe",
            ],
            home=self.home_carol,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertTrue(carol_mount["observe"])
        self.assertEqual(carol_mount["delivery"], "read-only")

        # 3. Alice refreshes to learn Bob's signed profile, then sends direct + broadcast mail.
        alice_refresh = _run_cli(
            ["team", "refresh", "team1"],
            home=self.home_alice,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertGreaterEqual(alice_refresh["received"], 1)

        direct_sent = _run_cli(
            [
                "--mailbox",
                "team1",
                "send",
                "--from",
                "agy@alice",
                "--to",
                "agy@bob",
                "--subject",
                "Direct Intranet Handoff",
                "--body",
                "Signed direct message over HTTP+SQLite.",
                "--json",
            ],
            home=self.home_alice,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(direct_sent["delivery"], "verified")
        direct_id = direct_sent["id"]

        bcast_sent = _run_cli(
            [
                "--mailbox",
                "team1",
                "send",
                "--from",
                "agy@alice",
                "--to",
                "all@all",
                "--subject",
                "Team Broadcast",
                "--body",
                "Zero-Git broadcast verified.",
                "--json",
            ],
            home=self.home_alice,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(bcast_sent["delivery"], "verified")
        bcast_id = bcast_sent["id"]

        # 4. Bob refreshes and reads both verified signed messages via CLI.
        bob_refresh = _run_cli(
            ["team", "refresh", "team1"],
            home=self.home_bob,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(bob_refresh["received"], 2)
        self.assertEqual(bob_refresh["unsigned"], 0)

        bob_inbox = _run_cli(
            ["--mailbox", "team1", "inbox", "--as", "agy@bob", "--json"],
            home=self.home_bob,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        inbox_items = bob_inbox if isinstance(bob_inbox, list) else bob_inbox["messages"]
        inbox_ids = {m["id"] for m in inbox_items}
        self.assertIn(direct_id, inbox_ids)
        self.assertIn(bcast_id, inbox_ids)

        bob_read = _run_cli(
            ["--mailbox", "team1", "read", direct_id, "--as", "agy@bob", "--json"],
            home=self.home_bob,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(bob_read["id"], direct_id)
        self.assertEqual(bob_read["from"], "agy@alice")
        self.assertIn("Signed direct message over HTTP+SQLite.", bob_read["body"])
        self.assertTrue(any(r.startswith("amail:sig:") for r in bob_read["refs"]))

        # 5. Start amail-web HTTP server against Bob's isolated HOME (no .git anywhere).
        with (
            patch.object(Path, "home", return_value=self.home_bob),
            patch.dict(
                os.environ,
                {
                    "AMAIL_E2E_TOKEN": self.token,
                    "AGENT_MAIL_HOME": str(self.home_bob / ".agent_mail"),
                },
            ),
        ):
            internal_store = MailStore(home=self.home_bob / ".agent_mail")
            internal_store.init()
            web_srv = AgentMailWebServer(
                ("127.0.0.1", 0),
                internal_store,
                default_agent="human",
            )
            web_thread = threading.Thread(target=web_srv.serve_forever, daemon=True)
            web_thread.start()
            try:
                web_port = web_srv.server_address[1]

                # GET /api/overview succeeds with is_repo=False (no Git error).
                st, overview_data = _http_json(web_port, "GET", "/api/overview")
                self.assertEqual(st, 200)
                self.assertFalse(overview_data["git"]["is_repo"])

                # GET /api/mailboxes lists team1 cleanly.
                st, boxes_data = _http_json(web_port, "GET", "/api/mailboxes")
                self.assertEqual(st, 200)
                self.assertEqual(len(boxes_data["boxes"]), 1)
                box_row = boxes_data["boxes"][0]
                self.assertEqual(box_row["alias"], "team1")
                self.assertEqual(box_row["store_id"], self.store_id)
                member_users = {m["username"] for m in box_row["members"]}
                self.assertEqual(member_users, {"alice", "bob"})

                # POST /api/mailboxes list returns Alice's messages.
                st, listed = _http_json(
                    web_port,
                    "POST",
                    "/api/mailboxes",
                    {
                        "action": "list",
                        "store_id": self.store_id,
                        "identity": "agy@bob",
                        "view": "all",
                    },
                    mailbox_hdr=True,
                )
                self.assertEqual(st, 200)
                listed_ids = {m["id"] for m in listed["messages"]}
                self.assertIn(direct_id, listed_ids)
                self.assertIn(bcast_id, listed_ids)

                # POST /api/mailboxes thread reads message body.
                st, thread_data = _http_json(
                    web_port,
                    "POST",
                    "/api/mailboxes",
                    {
                        "action": "thread",
                        "store_id": self.store_id,
                        "identity": "agy@bob",
                        "thread_id": direct_id,
                    },
                    mailbox_hdr=True,
                )
                self.assertEqual(st, 200)
                self.assertEqual(len(thread_data["messages"]), 1)
                self.assertIn(
                    "Signed direct message over HTTP+SQLite.",
                    thread_data["messages"][0]["body"],
                )

                # POST /api/mailboxes sync refreshes via HTTP+SQLite with zero Git errors.
                st, sync_data = _http_json(
                    web_port,
                    "POST",
                    "/api/mailboxes",
                    {
                        "action": "sync",
                        "store_id": self.store_id,
                        "identity": "agy@bob",
                        "pull_only": True,
                    },
                    mailbox_hdr=True,
                )
                self.assertEqual(st, 200)
                self.assertEqual(sync_data["mailbox"], "team1")
                self.assertEqual(sync_data["unsigned"], 0)

                # POST /api/mailboxes send publishes a signed reply from amail-web.
                st, web_sent = _http_json(
                    web_port,
                    "POST",
                    "/api/mailboxes",
                    {
                        "action": "send",
                        "store_id": self.store_id,
                        "identity": "human@bob",
                        "from_agent": "human@bob",
                        "to": "human@alice",
                        "subject": "Reply from Web UI",
                        "body": "Sent cleanly from amail-web without Git.",
                        "type": "note",
                    },
                    mailbox_hdr=True,
                )
                self.assertEqual(st, 200)
                self.assertEqual(web_sent["delivery"], "verified")
            finally:
                web_srv.shutdown()
                web_srv.server_close()
                web_thread.join(timeout=5)

    def test_join_none_and_default_os_username_fallback(self):
        home_dave = self.root / "home_dave"
        home_dave.mkdir(mode=0o700)
        env_tok = {"AMAIL_E2E_TOKEN": self.token, "USER": "dave_eda"}

        # Bootstrap a fresh store without explicit --store-id or --username.
        res = _run_cli(
            [
                "team",
                "mount",
                "edateam",
                "--endpoint",
                self.endpoint,
                "--token",
                "env:AMAIL_E2E_TOKEN",
                "--bootstrap",
                "--join",
                "none",
            ],
            home=home_dave,
            extra_env=env_tok,
            forbidden_bin=self.forbidden_bin,
        )
        self.assertEqual(res["alias"], "edateam")
        self.assertEqual(res["delivery"], "skipped")
        self.assertIsNone(res["introduction"])

        cfg = json.loads((home_dave / ".config/agent-mail/mailboxes.json").read_text())
        self.assertEqual(cfg["edateam"]["me"], "human@dave-eda")
        self.assertEqual(
            cfg["edateam"]["transport"],
            {
                "kind": "http-sqlite",
                "endpoint": self.endpoint,
                "auth_ref": "AMAIL_E2E_TOKEN",
            },
        )


if __name__ == "__main__":
    unittest.main()
