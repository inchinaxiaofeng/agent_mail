from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_mail import mailbox_api, mailboxes as mb, team
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.ids import generate_id
from agent_mail.models import Message, utc_now_iso
from agent_mail.store import MailStore
from agent_mail.web import AgentMailWebServer


def _http(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    req_headers = {
        "Host": f"127.0.0.1:{port}",
        "Origin": f"http://127.0.0.1:{port}",
    }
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
    return resp.status, json.loads(raw)


class TestTeamScopeAndMarkAllRead(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name).resolve()
        self.home_patch = patch.object(Path, "home", return_value=self.tmp_home)
        self.home_patch.start()
        self.env_patch = patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("AGENT_MAIL_CONFIG_DIR", None)
        os.environ.pop("AGENT_MAIL_HOME", None)

        self.internal = MailStore(home=self.tmp_home / ".agent_mail", node="mac-test")
        self.internal.init()

        mb.bind(
            "ppt",
            "org/team-ppt",
            "998877",
            "human@charlie",
            [],
        )
        self.box = team.configure("ppt", "codex", "codex", [])
        self.team_store = mb.open_box(self.box)

        self.server = AgentMailWebServer(
            ("127.0.0.1", 0),
            store=self.internal,
            default_agent="human",
            quiet=True,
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

    def _inject_team_msg(
        self,
        from_agent: str,
        to: list[str],
        subject: str,
        body: str,
        refs: list[str] | None = None,
    ) -> dict:
        mid = generate_id()
        now = utc_now_iso()
        msg = Message(
            id=mid,
            thread_id=mid,
            from_agent=from_agent,
            to=list(to),
            cc=[],
            type="note",
            priority="normal",
            subject=subject,
            body=body,
            created_at=now,
            node="remote-node",
            refs=list(refs or []),
        )
        self.team_store.messages_dir.mkdir(parents=True, exist_ok=True)
        (self.team_store.messages_dir / f"{mid}.md").write_text(
            dump_frontmatter(msg.to_frontmatter(), msg.body), encoding="utf-8"
        )
        return msg.to_dict(include_body=True)

    def _mb_post(self, payload: dict) -> tuple[int, dict]:
        return _http(
            self.port,
            "POST",
            "/api/mailboxes",
            body=payload,
            headers={"X-Amail": "mailboxes"},
        )

    def test_unrelated_peer_to_peer_team_messages_hidden_and_never_unread(self) -> None:
        # Unrelated peer-to-peer message between alice and bob
        unrelated = self._inject_team_msg(
            "codex@alice",
            ["codex@bob"],
            "Alice to Bob private sync",
            "Should not appear in charlie's default view or unread counts.",
        )
        # Message addressed to charlie's local agent (codex@charlie)
        to_local_agent = self._inject_team_msg(
            "codex@alice",
            ["codex@charlie"],
            "Task for charlie's codex",
            "Please review PR #42.",
        )
        # Message addressed directly to human@charlie
        to_human = self._inject_team_msg(
            "human@bob",
            ["human@charlie"],
            "Hello Charlie",
            "Direct note to human@charlie.",
        )
        # Broadcast to all@all
        broadcast = self._inject_team_msg(
            "human@alice",
            ["all@all"],
            "Team announcement",
            "Everyone read this.",
        )
        # Group message that does NOT include charlie
        other_group = self._inject_team_msg(
            "human@alice",
            ["#infra"],
            "Infra only",
            "Not for charlie.",
            refs=["amail:member:human@bob"],
        )

        # 1. Mailbox GET counts must NOT include unrelated messages in unread or total_messages
        status, mb_get = _http(self.port, "GET", "/api/mailboxes")
        self.assertEqual(status, 200)
        ppt_box = next(b for b in mb_get["boxes"] if b["store_id"] == self.box["store_id"])
        self.assertEqual(ppt_box["unread"], 2)  # to_human + broadcast
        self.assertEqual(ppt_box["total_messages"], 3)  # to_local_agent + to_human + broadcast
        self.assertEqual(ppt_box["counts_by_identity"]["human@charlie"]["unread"], 2)
        self.assertEqual(ppt_box["counts_by_identity"]["human@charlie"]["total_messages"], 3)
        self.assertEqual(ppt_box["counts_by_identity"]["codex@charlie"]["unread"], 2)  # to_local_agent + broadcast
        self.assertEqual(ppt_box["counts_by_identity"]["codex@charlie"]["total_messages"], 2)

        # 2. Default 'all' view for human@charlie excludes unrelated & other_group,
        #    includes own local agent's message (marked read, NOT unread), plus direct & broadcast (unread)
        status, list_human = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "list",
                "identity": "human@charlie",
                "view": "all",
            }
        )
        self.assertEqual(status, 200)
        by_id = {m["id"]: m for m in list_human["messages"]}
        self.assertNotIn(unrelated["id"], by_id)
        self.assertNotIn(other_group["id"], by_id)
        self.assertEqual(set(by_id), {to_local_agent["id"], to_human["id"], broadcast["id"]})
        self.assertTrue(by_id[to_local_agent["id"]]["is_read"])  # Not addressed to human@charlie
        self.assertFalse(by_id[to_human["id"]]["is_read"])
        self.assertFalse(by_id[broadcast["id"]]["is_read"])

        # 3. Default 'all' view for codex@charlie only includes messages addressed to / sent by codex@charlie
        status, list_codex = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "list",
                "identity": "codex@charlie",
                "view": "all",
            }
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            {m["id"] for m in list_codex["messages"]},
            {to_local_agent["id"], broadcast["id"]},
        )

        # 4. Explicit opt-in scope="repo" shows unrelated messages, but NEVER marks them unread
        status, list_repo = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "list",
                "identity": "human@charlie",
                "view": "all",
                "scope": "repo",
            }
        )
        self.assertEqual(status, 200)
        repo_by_id = {m["id"]: m for m in list_repo["messages"]}
        self.assertIn(unrelated["id"], repo_by_id)
        self.assertIn(other_group["id"], repo_by_id)
        self.assertTrue(repo_by_id[unrelated["id"]]["is_read"])
        self.assertTrue(repo_by_id[other_group["id"]]["is_read"])

        # 5. Opening the unrelated thread directly also reports is_read=True (no unread badge)
        status, thread_res = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "thread",
                "identity": "human@charlie",
                "thread_id": unrelated["thread_id"],
            }
        )
        self.assertEqual(status, 200)
        self.assertTrue(thread_res["messages"][0]["is_read"])

        # 6. Unread filter with scope="repo" still excludes unrelated messages
        status, repo_unread = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "list",
                "identity": "human@charlie",
                "view": "all",
                "scope": "repo",
                "unread": True,
            }
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            {m["id"] for m in repo_unread["messages"]},
            {to_human["id"], broadcast["id"]},
        )

    def test_mark_all_read_internal_mailbox(self) -> None:
        m1 = self.internal.send_message("codex", ["human"], "Msg 1", "Body 1")
        m2 = self.internal.send_message("agy", ["all"], "Msg 2", "Body 2")
        m_other = self.internal.send_message("agy", ["codex"], "For codex only", "Body 3")
        m_archived = self.internal.send_message("codex", ["human"], "Archived", "Body 4")
        self.internal.mark_messages("human", [m_archived["id"]], read=False, archive=True)

        status, ov_before = _http(self.port, "GET", "/api/overview?agent=human")
        self.assertEqual(status, 200)
        self.assertEqual(ov_before["counts"]["unread"], 2)

        # Mark all read for human
        status, res = _http(
            self.port,
            "POST",
            "/api/messages/state",
            body={"agent": "human", "action": "mark_all_read"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["updated"], 2)
        self.assertEqual(set(res["updated_ids"]), {m1["id"], m2["id"]})

        # Unread drops to 0 for human, while codex's unread message is untouched
        status, ov_after = _http(self.port, "GET", "/api/overview?agent=human")
        self.assertEqual(status, 200)
        self.assertEqual(ov_after["counts"]["unread"], 0)

        status, ov_codex = _http(self.port, "GET", "/api/overview?agent=codex")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(ov_codex["counts"]["unread"], 1)
        self.assertFalse(self.internal.read_message(m_other["id"], agent_id="codex")["is_read"])

        # Idempotent second call returns updated=0
        status, res2 = _http(
            self.port,
            "POST",
            "/api/messages/state",
            body={"agent": "human", "ids": ["*"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res2["updated"], 0)

    def test_mark_all_read_team_mailbox_and_v1_endpoint(self) -> None:
        m_human_1 = self._inject_team_msg("human@alice", ["human@charlie"], "H1", "Hello 1")
        m_human_2 = self._inject_team_msg("human@bob", ["all@all"], "H2", "Hello all")
        m_codex = self._inject_team_msg("codex@alice", ["codex@charlie"], "C1", "Code task")
        self._inject_team_msg("codex@alice", ["codex@bob"], "Unrelated", "Skip me")

        rev_before = mailbox_api.revision(self.internal)

        # Mark all read for human@charlie via /api/mailboxes
        status, res = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "mark-all-read",
                "identity": "human@charlie",
            }
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["updated"], 2)
        self.assertEqual(set(res["updated_ids"]), {m_human_1["id"], m_human_2["id"]})
        self.assertNotEqual(mailbox_api.revision(self.internal), rev_before)

        # human@charlie unread is 0, codex@charlie still has 2 unread (m_codex + m_human_2 broadcast)
        status, mb_after = _http(self.port, "GET", "/api/mailboxes")
        self.assertEqual(status, 200)
        ppt_box = next(b for b in mb_after["boxes"] if b["store_id"] == self.box["store_id"])
        self.assertEqual(ppt_box["unread"], 0)
        self.assertEqual(ppt_box["counts_by_identity"]["human@charlie"]["unread"], 0)
        self.assertEqual(ppt_box["counts_by_identity"]["codex@charlie"]["unread"], 2)

        # Idempotent second call for human@charlie
        status, res2 = self._mb_post(
            {
                "store_id": self.box["store_id"],
                "action": "mark-all-read",
                "identity": "human@charlie",
            }
        )
        self.assertEqual(status, 200)
        self.assertEqual(res2["updated"], 0)

        # Mark all read for codex@charlie via /api/v1/mailboxes/<mailbox>/mark-all-read
        status, v1_res = _http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.box['alias']}/mark-all-read",
            body={"agent": "codex@charlie"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(v1_res["updated"], 2)
        self.assertEqual(set(v1_res["updated_ids"]), {m_codex["id"], m_human_2["id"]})

        # Second call via v1 is idempotent
        status, v1_res2 = _http(
            self.port,
            "POST",
            f"/api/v1/mailboxes/{self.box['alias']}/mark-all-read",
            body={"agent": "codex@charlie"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(v1_res2["updated"], 0)


if __name__ == "__main__":
    unittest.main()
