"""Wave 2 tests for v1.24 GitHub Rooms: 3 cursors, cache-first listing, ETag 304,
decoupled sync, default notifications, controlled auto-wakeup, and owner_badges."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_mail import (
    agy_desktop,
    github_auth,
    github_rooms,
    hub,
    mailbox_api,
    mailboxes,
    room_router,
    team_desktop,
)
from agent_mail.store import MailStore
from agent_mail.web import create_server
from tests.test_github_rooms import REPO, URL, make_github_stub


class GitHubRoomsV124Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.db_file = self.tmp / ".config" / "agent-mail" / "github_rooms.sqlite3"
        self.enter(
            patch.dict(
                os.environ,
                HOME=str(self.tmp),
                USERPROFILE=str(self.tmp),
                AMAIL_GITHUB_ROOMS_DB=str(self.db_file),
                AMAIL_HUB_REPO="",
                AMAIL_HUB_TOKEN="",
                AMAIL_HUB_WRITE_TOKEN="",
            )
        )
        self.box = {
            "alias": "work",
            "me": "human@bob",
            "repository": REPO,
            "repository_id": "77",
            "enabled": True,
            "observe": False,
            "peers": ["codex@bob", "agy@bob"],
            "store_id": "B" * 26,
            "github_auth": "keychain",
            "hub_levels": {"issues": "write", "discussions": "write"},
            "agy_router": {"identity": "agy@bob", "router": "sid-router-1"},
        }
        self.state = {
            "next_comment_id": 20,
            "issues": [
                {
                    "number": 7,
                    "html_url": f"{URL}/issues/7",
                    "user": {"login": "alice"},
                    "title": "Fix background retry",
                    "body": "Retry logic loops.\n## 验收标准\nRun once.",
                    "assignees": [],
                    "comments": 1,
                    "state": "open",
                    "locked": False,
                    "updated_at": "2026-12-29T10:00:00Z",
                }
            ],
            "issue_comments": {
                7: [
                    {
                        "id": 1,
                        "html_url": f"{URL}/issues/7#issuecomment-1",
                        "body": "Plain human comment without mention",
                        "user": {"login": "sam"},
                    }
                ]
            },
            "discussions": [
                {
                    "id": "D_3",
                    "number": 3,
                    "url": f"{URL}/discussions/3",
                    "title": "Architecture Q&A",
                    "body": "Should we cache locally?",
                    "author": {"login": "alice"},
                    "updatedAt": "2026-12-29T09:00:00Z",
                    "category": {"name": "Engineering"},
                    "answer": None,
                    "comments": {"totalCount": 1},
                }
            ],
            "disc_comments": {
                3: [
                    {
                        "url": f"{URL}/discussions/3#discussioncomment-1",
                        "body": "Yes, local cache is much faster.",
                        "author": {"login": "sam"},
                    }
                ]
            },
        }
        self.enter(patch.object(mailboxes, "entries", return_value={"work": self.box}))
        self.enter(patch.object(github_auth, "token", return_value="fixture_secret"))
        self.net_patcher = patch.object(hub, "request", side_effect=make_github_stub(self.state))
        self.net = self.enter(self.net_patcher)

    def enter(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def test_three_cursors_mark_read_preview_and_notify_mode(self):
        self.assertEqual(github_rooms.unread_count(), 0)
        github_rooms.sync_repo(self.box)
        self.assertEqual(github_rooms.unread_count(), 2)
        self.assertEqual(github_rooms.unread_count(REPO, "discussions"), 1)
        self.assertEqual(github_rooms.unread_count(REPO, "issues"), 1)

        # Preview detail must NOT clear unread.
        github_rooms.get_room_detail("work", "discussions", 3, preview=True)
        self.assertEqual(github_rooms.unread_count(REPO, "discussions"), 1)

        # Normal detail open clears unread via human_seen_key.
        detail = github_rooms.get_room_detail("work", "discussions", 3)
        self.assertEqual(detail["membership"]["human_seen_key"], detail["membership"]["latest_activity_key"])
        self.assertEqual(github_rooms.unread_count(REPO, "discussions"), 0)
        self.assertEqual(github_rooms.unread_count(), 1)

        # mark_room_read clears issue #7 unread.
        github_rooms.mark_room_read("work", "issues", 7)
        self.assertEqual(github_rooms.unread_count(), 0)

        # New activity makes discussion #3 unread again; muting notify_mode excludes it from unread.
        self.state["discussions"][0]["comments"]["totalCount"] += 1
        self.state["discussions"][0]["updatedAt"] = "2026-12-29T11:00:00Z"
        github_rooms.sync_repo(self.box)
        self.assertEqual(github_rooms.unread_count(), 1)

        settings = github_rooms.set_room_settings("work", "discussions", 3, notify_mode="muted", assigned_sid="sid-dedicated-1")
        self.assertEqual(settings["notify_mode"], "muted")
        self.assertEqual(settings["assigned_sid"], "sid-dedicated-1")
        self.assertEqual(github_rooms.unread_count(), 0)

        github_rooms.set_room_settings("work", "discussions", 3, notify_mode="default")
        self.assertEqual(github_rooms.unread_count(), 1)

    def test_legacy_db_schema_migration_is_idempotent(self):
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_file))
        conn.executescript(
            """
            CREATE TABLE rooms (
                repo_key TEXT NOT NULL, repo TEXT NOT NULL, kind TEXT NOT NULL, number INTEGER NOT NULL,
                alias TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
                comment_count INTEGER NOT NULL DEFAULT 0, body_preview TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'discovered', decided_by TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '', assigned_sid TEXT NOT NULL DEFAULT '',
                last_seen_key TEXT NOT NULL DEFAULT '', last_notified_key TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (repo_key, kind, number)
            );
            INSERT INTO rooms (repo_key, repo, kind, number, updated_at, comment_count, status, last_seen_key)
            VALUES ('example/research', 'Example/Research', 'discussions', 3, '2026-12-29T09:00:00Z', 1, 'joined', '1:2026-12-29T09:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        mem = github_rooms.get_membership(REPO, "discussions", 3)
        self.assertEqual(mem["latest_activity_key"], "1:2026-12-29T09:00:00Z")
        self.assertEqual(mem["human_seen_key"], "1:2026-12-29T09:00:00Z")
        self.assertEqual(mem["notify_mode"], "default")
        self.assertEqual(github_rooms.unread_count(), 0)

    def test_cache_first_list_preserves_old_joined_rooms_beyond_top_20(self):
        # Seed an older joined room #1 in SQLite.
        github_rooms.upsert_items(
            REPO,
            "discussions",
            [{
                "number": 1,
                "title": "Old joined architecture thread",
                "url": f"{URL}/discussions/1",
                "by": "alice",
                "updated": "2026-12-01T00:00:00Z",
                "comment_count": 4,
                "summary": "Legacy thread",
            }],
            alias="work",
        )
        github_rooms.set_membership(REPO, "discussions", 1, "joined", decided_by="human")

        # Remote GitHub only returns discussion #3 (simulating #1 falling off top 20).
        remote_list = github_rooms.list_rooms("work", "discussions", force_remote=True)
        nums = [it["number"] for it in remote_list["items"]]
        self.assertIn(1, nums)
        self.assertIn(3, nums)

        # cached_only must not call GitHub at all and must return both items + unread count.
        self.net.reset_mock()
        cached_list = github_rooms.list_rooms("work", "discussions", cached_only=True)
        self.net.assert_not_called()
        self.assertTrue(cached_list["from_cache"])
        self.assertEqual(sorted(it["number"] for it in cached_list["items"]), [1, 3])
        self.assertEqual(cached_list["unread"], 2)

    def test_hub_request_etag_304_and_detail_cache_hit(self):
        # Test hub.request directly with real urllib opener mocked to return 200 then 304.
        self.net_patcher.stop()

        class _FakeResp:
            def __init__(self, body, headers):
                self._body = body
                self.headers = headers

            def read(self, _n=-1):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = []
        issue_payload = self.state["issues"][0]

        class _FakeOpener:
            def open(self, req, timeout=15):
                calls.append(dict(req.header_items()))
                if req.get_header("If-none-match") == 'W/"abc"':
                    raise urllib.error.HTTPError(
                        req.full_url, 304, "Not Modified", {"ETag": 'W/"abc"'}, io.BytesIO(b"")
                    )
                return _FakeResp(
                    json.dumps(issue_payload).encode(),
                    {"ETag": 'W/"abc"'},
                )

        with patch.object(urllib.request, "build_opener", return_value=_FakeOpener()):
            data, etag = hub.request(f"repos/{REPO}/issues/7", "tok_123", return_etag=True)
            self.assertEqual(data["number"], 7)
            self.assertEqual(etag, 'W/"abc"')

            res, etag2 = hub.request(f"repos/{REPO}/issues/7", "tok_123", etag=etag, return_etag=True)
            self.assertIs(res, hub.NOT_MODIFIED)
            self.assertEqual(etag2, 'W/"abc"')
            self.assertEqual(calls[1].get("If-none-match"), 'W/"abc"')

    def test_revision_and_owner_badges_include_room_unread(self):
        from agent_mail.store import ExternalStore
        ext = ExternalStore(mailboxes.location(self.box["store_id"]))
        ext.init()
        ext.meta_path.write_text(json.dumps({"store_id": self.box["store_id"]}))
        store = MailStore(self.tmp / ".agent_mail")
        rev_before = mailbox_api.revision(store)

        server = create_server(home=self.tmp / ".agent_mail", port=0, quiet=True)
        base = f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()

        def get_json(path):
            req = urllib.request.Request(base + path, headers={"Origin": base})
            with urllib.request.urlopen(req, timeout=4) as res:
                return res.code, json.loads(res.read().decode())

        def post_room(path, payload):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Origin": base, "X-Amail": "room"},
            )
            with urllib.request.urlopen(req, timeout=4) as res:
                return res.code, json.loads(res.read().decode())

        code, badges0 = get_json("/api/mailboxes?unread=1&reviews=1")
        self.assertEqual(code, 200)
        self.assertEqual(badges0["room_unread"], 0)

        # Trigger sync via API -> room DB created -> revision changes & room_unread becomes 2
        code, sync_res = post_room("/api/room/sync", {"repo": "work"})
        self.assertEqual(code, 200)
        self.assertEqual(sync_res["room_unread"], 2)

        rev_after = mailbox_api.revision(store)
        self.assertNotEqual(rev_before, rev_after)

        code, badges1 = get_json("/api/mailboxes?unread=1&reviews=1")
        self.assertEqual(code, 200)
        self.assertEqual(badges1["room_unread"], 2)

        # Mark one read via API
        code, mr = post_room("/api/room/mark-read", {"repo": REPO, "kind": "discussions", "number": 3})
        self.assertEqual(code, 200)
        self.assertEqual(mr["room_unread"], 1)

        # Settings API
        code, st = post_room(
            "/api/room/settings",
            {"repo": REPO, "kind": "issues", "number": 7, "assigned_sid": "sid-9", "notify_mode": "muted"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(st["membership"]["assigned_sid"], "sid-9")
        self.assertEqual(st["membership"]["notify_mode"], "muted")
        self.assertEqual(st["room_unread"], 0)

    def test_decoupled_sync_runs_without_router_and_in_observe_mode(self):
        # Remove router and enable observe mode
        self.box.pop("agy_router")
        self.box["observe"] = True
        scheduler = room_router.RoomRouterScheduler(interval=0.0)

        with patch.object(room_router.mailbox_events, "notify") as mock_notify, \
                patch.object(agy_desktop, "send_turn") as send_turn:
            res = scheduler.tick(self.box, force=True)
            self.assertIsNotNone(res)
            self.assertEqual(res["notified"], 2)
            self.assertEqual(res["unread"], 2)
            self.assertEqual(res["triage"], 0)
            self.assertEqual(res["updates"], 0)
            mock_notify.assert_called_once()
            send_turn.assert_not_called()

            # Second tick is deduplicated via human_notified_key (no repeat macOS notification).
            mock_notify.reset_mock()
            res2 = scheduler.tick(self.box, force=True)
            self.assertEqual(res2["notified"], 0)
            mock_notify.assert_not_called()

    def test_controlled_wakeup_only_on_assigned_sid_or_mention_and_retries_waiting(self):
        fake_sessions = {
            "sid-router-1": {"role": "router", "workspace": "/tmp/ws", "origin": "desktop"},
            "sid-dedicated": {"role": "worker", "workspace": "/tmp/ws2", "origin": "desktop"},
        }
        fake_reg = MagicMock()
        fake_reg.sessions.return_value = fake_sessions

        scheduler = room_router.RoomRouterScheduler(interval=0.0)
        with patch.object(team_desktop, "registry", return_value=fake_reg), \
                patch.object(room_router.mailbox_events, "notify") as mock_notify, \
                patch.object(agy_desktop, "send_turn", return_value="completed") as send_turn:
            # 1. Plain comments without assigned_sid or @agent -> notify human, DO NOT wake agent!
            r1 = scheduler.tick(self.box, force=True)
            self.assertEqual(r1["notified"], 2)
            self.assertEqual((r1["triage"], r1["updates"], r1["queued"]), (0, 0, 0))
            mock_notify.assert_called_once()
            send_turn.assert_not_called()

            # 2. Join discussion #3 WITHOUT assigned_sid, add plain comment -> still DO NOT wake agent!
            github_rooms.set_membership(REPO, "discussions", 3, "joined", decided_by="human")
            self.state["disc_comments"][3].append({
                "url": f"{URL}/discussions/3#discussioncomment-2",
                "body": "Just a normal human reply",
                "author": {"login": "alice"},
            })
            self.state["discussions"][0]["comments"]["totalCount"] += 1
            self.state["discussions"][0]["updatedAt"] = "2026-12-29T12:00:00Z"
            r2 = scheduler.tick(self.box, force=True)
            self.assertEqual(r2["notified"], 1)
            self.assertEqual(r2["updates"], 0)
            send_turn.assert_not_called()

            # 3. Bind assigned_sid to discussion #3 and add comment -> wakes sid-dedicated!
            github_rooms.set_room_settings(REPO, "discussions", 3, assigned_sid="sid-dedicated")
            self.state["disc_comments"][3].append({
                "url": f"{URL}/discussions/3#discussioncomment-3",
                "body": "New update for dedicated session",
                "author": {"login": "alice"},
            })
            self.state["discussions"][0]["comments"]["totalCount"] += 1
            self.state["discussions"][0]["updatedAt"] = "2026-12-29T12:30:00Z"
            r3 = scheduler.tick(self.box, force=True)
            self.assertEqual(r3["updates"], 1)
            self.assertEqual(send_turn.call_count, 1)
            self.assertEqual(send_turn.call_args.args[0], "sid-dedicated")

        # 4. @agy mention on issue #7 when session is busy ("waiting") -> queued in room_dispatch & retried next tick!
        self.state["issue_comments"][7].append({
            "id": 2,
            "html_url": f"{URL}/issues/7#issuecomment-2",
            "body": "Hey @agy please check this bug",
            "user": {"login": "sam"},
        })
        self.state["issues"][0]["comments"] += 1
        self.state["issues"][0]["updated_at"] = "2026-12-29T13:00:00Z"

        with patch.object(team_desktop, "registry", return_value=fake_reg), \
                patch.object(room_router.mailbox_events, "notify"), \
                patch.object(agy_desktop, "send_turn", return_value="waiting") as send_turn:
            r4 = scheduler.tick(self.box, force=True)
            self.assertEqual(r4["triage"], 0)
            self.assertEqual(send_turn.call_count, 1)
            pending = github_rooms.pending_dispatches(REPO)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["status"], "waiting")
            self.assertEqual(pending[0]["attempts"], 1)

        with patch.object(team_desktop, "registry", return_value=fake_reg), \
                patch.object(room_router.mailbox_events, "notify"), \
                patch.object(agy_desktop, "send_turn", return_value="completed") as send_turn:
            r5 = scheduler.tick(self.box, force=True)
            self.assertEqual(r5["triage"], 1)
            self.assertEqual(send_turn.call_count, 1)
            self.assertEqual(github_rooms.pending_dispatches(REPO), [])

    def test_concurrent_comment_after_self_comment_is_not_swallowed(self):
        github_rooms.sync_repo(self.box)
        github_rooms.set_membership(REPO, "discussions", 3, "joined", decided_by="human")
        github_rooms.mark_room_read(REPO, "discussions", 3)

        # Post our own comment (comment #20)
        github_rooms.post_comment(REPO, "discussions", 3, "My own reply")

        # Before next sync, colleague ALSO posts comment #21!
        self.state["disc_comments"][3].append({
            "url": f"{URL}/discussions/3#discussioncomment-21",
            "body": "Concurrent colleague reply",
            "author": {"login": "alice"},
        })
        self.state["discussions"][0]["comments"]["totalCount"] += 1
        self.state["discussions"][0]["updatedAt"] = "2026-12-29T14:00:00Z"

        synced = github_rooms.sync_repo(self.box)
        # Must NOT be swallowed as pure self comment!
        disc_updates = [
            u for u in synced["human_unread_updates"]
            if u["kind"] == "discussions" and u["number"] == 3
        ]
        self.assertEqual(len(disc_updates), 1)
        self.assertEqual(disc_updates[0]["last_comment_author"], "alice")


if __name__ == "__main__":
    unittest.main()
