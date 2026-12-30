from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_mail import contact_notes, mailboxes as mb
from agent_mail.mailbox_api import revision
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


class TestContactNotes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name).resolve()
        self.home_patch = patch.object(Path, "home", return_value=self.tmp_home)
        self.home_patch.start()
        self.env_patch = patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("AGENT_MAIL_CONFIG_DIR", None)
        os.environ.pop("AGENT_MAIL_HOME", None)

        self.store = MailStore(home=self.tmp_home / ".agent_mail", node="mac-test")
        self.store.init()
        self.store.register_agent("codex", role="Implementer", note="Public bio")
        self.store.register_agent("cc", role="Reviewer")

        self.server = AgentMailWebServer(("127.0.0.1", 0), store=self.store, default_agent="human", quiet=True)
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

    def test_storage_atomic_permissions_and_env_override(self) -> None:
        custom_dir = self.tmp_home / "custom_cfg"
        with patch.dict(os.environ, {"AGENT_MAIL_CONFIG_DIR": str(custom_dir)}):
            self.assertEqual(contact_notes.notes_path(), custom_dir / "contact_notes.json")
            saved = contact_notes.set_note("internal", "codex", alias="小C", note="主力写代码")
            self.assertFalse(saved["deleted"])
            self.assertEqual(saved["alias"], "小C")
            self.assertEqual(saved["note"], "主力写代码")
            self.assertTrue(saved["updated_at"])

            path = contact_notes.notes_path()
            self.assertTrue(path.is_file())
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            loaded = contact_notes.get_note("internal", "codex")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["alias"], "小C")

            # Empty alias and note deletes entry
            cleared = contact_notes.set_note("internal", "codex", alias="  ", note="")
            self.assertTrue(cleared["deleted"])
            self.assertIsNone(contact_notes.get_note("internal", "codex"))
            self.assertEqual(contact_notes.load_all(), {})

    def test_validation_rejects_bad_scope_or_addr(self) -> None:
        with self.assertRaises(ValidationError):
            contact_notes.set_note("bad-scope", "codex", alias="x")
        with self.assertRaises(ValidationError):
            contact_notes.set_note("internal", "", alias="x")
        with self.assertRaises(ValidationError):
            contact_notes.set_note("internal", "bad\naddr", alias="x")

    def test_internal_peer_enrichment_and_revision_bump(self) -> None:
        rev_before = revision(self.store)

        status, res = _http_json(
            self.port,
            "POST",
            "/api/mailboxes",
            body={
                "action": "contact-note",
                "store_id": "internal",
                "address": "codex",
                "alias": "主力执行",
                "note": "优先派发后端任务",
            },
            headers={"X-Amail": "mailboxes"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["alias"], "主力执行")

        rev_after = revision(self.store)
        self.assertNotEqual(rev_before, rev_after)

        status, peers_resp = _http_json(self.port, "GET", "/api/peers")
        self.assertEqual(status, 200)
        by_id = {p["agent_id"]: p for p in peers_resp["peers"]}
        self.assertEqual(by_id["codex"]["local_alias"], "主力执行")
        self.assertEqual(by_id["codex"]["local_note"], "优先派发后端任务")
        self.assertEqual(by_id["cc"]["local_alias"], "")
        self.assertEqual(by_id["cc"]["local_note"], "")

    def test_external_observe_mailbox_note_never_leaks_to_store(self) -> None:
        box = mb.bind(
            "teambox",
            "org/team-mail",
            "987654",
            "human@alice",
            ["human@bob", "codex@bob"],
            mounting=True,  # observe=True (read-only external team mailbox)
        )
        self.assertTrue(box.get("observe"))
        ext_store = mb.open_box(box)
        msgs_before = list(ext_store._iter_messages())

        # Local note must succeed even on observe=True and non-owner contact
        status, saved = _http_json(
            self.port,
            "POST",
            "/api/mailboxes",
            body={
                "action": "contact-note",
                "store_id": box["store_id"],
                "address": "codex@bob",
                "alias": "Bob的Codex",
                "note": "只读设备也可本地备注",
            },
            headers={"X-Amail": "mailboxes"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(saved["alias"], "Bob的Codex")

        # Verify GET /api/mailboxes exposes contact_notes
        status, mb_resp = _http_json(self.port, "GET", "/api/mailboxes")
        self.assertEqual(status, 200)
        self.assertEqual(len(mb_resp["boxes"]), 1)
        notes_map = mb_resp["boxes"][0]["contact_notes"]
        self.assertEqual(notes_map["codex@bob"]["alias"], "Bob的Codex")
        self.assertEqual(notes_map["codex@bob"]["note"], "只读设备也可本地备注")

        # Verify ZERO messages or signed all@all announcements were written to the external store
        msgs_after = list(ext_store._iter_messages())
        self.assertEqual(len(msgs_after), len(msgs_before))
        self.assertEqual(msgs_after, [])


if __name__ == "__main__":
    unittest.main()
