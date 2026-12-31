"""Tests for GitHub Discussions/Issues rooms, direct comments, Web API, CLI, and Router dispatch."""
from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_mail import agy_desktop, cli, github_auth, github_rooms, hub, hub_access, mailboxes, room_router, team_delivery, team_desktop
from agent_mail.store import ValidationError
from agent_mail.web import create_server

REPO = "Example/Research"
URL = "https://github.com/" + REPO
ROOT = "repos/" + REPO


def make_github_stub(state):
    """Stateful mock for hub.request supporting REST issues and GraphQL discussions."""
    def _request(path, token, payload=None, *, writing=False):
        if path == "user":
            return {"login": "bob"}
        if path == ROOT:
            return {
                "full_name": REPO,
                "id": 77,
                "has_issues": True,
                "has_discussions": True,
                "visibility": "private",
                "default_branch": "main",
                "archived": False,
            }
        if path.startswith(ROOT + "/issues?"):
            return list(state["issues"])
        if path.startswith(ROOT + "/issues/") and "/comments" in path:
            num = int(path.split("/issues/")[1].split("/")[0])
            if writing:
                cid = state["next_comment_id"]
                state["next_comment_id"] += 1
                comment = {
                    "id": cid,
                    "html_url": f"{URL}/issues/{num}#issuecomment-{cid}",
                    "body": payload["body"],
                    "user": {"login": "bob"},
                }
                state["issue_comments"].setdefault(num, []).append(comment)
                for item in state["issues"]:
                    if item["number"] == num:
                        item["comments"] += 1
                        item["updated_at"] = f"2026-12-29T12:0{cid}:00Z"
                return comment
            return list(state["issue_comments"].get(num, []))
        if path.startswith(ROOT + "/issues/"):
            num = int(path.rsplit("/", 1)[1])
            for item in state["issues"]:
                if item["number"] == num:
                    return dict(item)
            raise ValidationError("not found")
        if path == "graphql":
            query = payload["query"]
            variables = payload.get("variables") or {}
            if query.startswith("mutation") and "AddDiscussionCommentInput" in query:
                cid = state["next_comment_id"]
                state["next_comment_id"] += 1
                disc_id = variables["i"]["discussionId"]
                disc = next(d for d in state["discussions"] if d["id"] == disc_id)
                url = f"{URL}/discussions/{disc['number']}#discussioncomment-{cid}"
                note = {"url": url, "body": variables["i"]["body"], "author": {"login": "bob"}}
                state["disc_comments"].setdefault(disc["number"], []).append(note)
                disc["comments"]["totalCount"] += 1
                disc["updatedAt"] = f"2026-12-29T12:0{cid}:00Z"
                return {"data": {"addDiscussionComment": {"comment": {"url": url}}}}
            if "discussion(number:$n)" in query:
                num = variables["n"]
                disc = next(d for d in state["discussions"] if d["number"] == num)
                notes = [
                    dict(n, replies={"totalCount": 0, "nodes": []})
                    for n in state["disc_comments"].get(num, [])
                ]
                return {
                    "data": {
                        "repository": {
                            "nameWithOwner": REPO,
                            "discussion": dict(
                                disc,
                                locked=False,
                                comments={
                                    "totalCount": len(notes),
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": notes,
                                },
                            ),
                        }
                    }
                }
            if "discussions(first:20" in query:
                return {
                    "data": {
                        "repository": {
                            "nameWithOwner": REPO,
                            "discussions": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [dict(d) for d in state["discussions"]],
                            },
                        }
                    }
                }
        raise AssertionError(f"Unexpected GitHub path: {path}")

    return _request


class GitHubRoomsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.db_file = self.tmp / "rooms.sqlite3"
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
            "next_comment_id": 10,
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
                        "body": "First issue comment",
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
                    "body": "Should router join automatically?",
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
                        "body": "Yes, let router decide.",
                        "author": {"login": "sam"},
                    }
                ]
            },
        }
        self.enter(patch.object(mailboxes, "entries", return_value={"work": self.box}))
        self.enter(patch.object(github_auth, "token", return_value="fixture_secret"))
        self.net = self.enter(patch.object(hub, "request", side_effect=make_github_stub(self.state)))

    def enter(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def test_parse_github_url(self):
        self.assertEqual(
            github_rooms.parse_github_url("https://github.com/Example/Research/discussions/3#discussioncomment-9"),
            ("Example/Research", "discussions", 3),
        )
        self.assertEqual(
            github_rooms.parse_github_url("https://github.com/Example/Research/issues/42?foo=1"),
            ("Example/Research", "issues", 42),
        )
        self.assertIsNone(github_rooms.parse_github_url("https://github.com/Example/Research/pull/5"))
        self.assertIsNone(github_rooms.parse_github_url("https://github.com/Example/../issues/5"))
        self.assertIsNone(github_rooms.parse_github_url("not-a-url"))

    def test_persistence_idempotent_membership_and_mounted_repos(self):
        listed = github_rooms.list_rooms("work", "discussions")
        self.assertEqual(listed["repo"], REPO)
        self.assertTrue(listed["can_comment"])
        self.assertEqual(len(listed["items"]), 1)
        self.assertEqual(listed["items"][0]["membership"]["status"], "discovered")

        m1 = github_rooms.set_membership("work", "discussions", 3, "joined", decided_by="human", reason="tracking")
        self.assertEqual(m1["status"], "joined")
        self.assertEqual(m1["decided_by"], "human")

        # Re-syncing list preserves membership state.
        listed_joined = github_rooms.list_rooms(REPO.lower(), "discussions", status="joined")
        self.assertEqual(len(listed_joined["items"]), 1)
        self.assertEqual(listed_joined["items"][0]["membership"]["status"], "joined")
        self.assertEqual(github_rooms.list_rooms("work", "discussions", status="muted")["items"], [])

        m2 = github_rooms.set_membership("work", "discussions", 3, "muted", decided_by="router:agy", reason="done")
        self.assertEqual(m2["status"], "muted")
        self.assertEqual(github_rooms.get_membership(REPO, "discussions", 3)["reason"], "done")

        with self.assertRaises(ValidationError):
            github_rooms.set_membership("work", "discussions", 3, "invalid", decided_by="human")

        repos = github_rooms.list_mounted_repos()
        self.assertEqual(len(repos), 1)
        self.assertTrue(repos[0]["can_write_discussions"])
        self.assertTrue(repos[0]["can_write_issues"])
        self.assertEqual(repos[0]["counts"], {"joined": 0, "discovered": 0, "muted": 1})

    def test_detail_and_direct_comments_for_discussions_and_issues(self):
        detail = github_rooms.get_room_detail("work", "discussions", 3)
        self.assertEqual(detail["title"], "Architecture Q&A")
        self.assertEqual(len(detail["comments"]), 1)
        self.assertTrue(detail["can_comment"])

        res_disc = github_rooms.post_comment("work", "discussions", 3, "Looks good!")
        self.assertTrue(res_disc["ok"])
        self.assertIn("#discussioncomment-", res_disc["url"])

        res_issue = github_rooms.post_comment("work", "issues", 7, "Working on a fix.")
        self.assertTrue(res_issue["ok"])
        self.assertIn("#issuecomment-", res_issue["url"])

        with self.assertRaises(ValidationError):
            github_rooms.post_comment("work", "issues", 7, "   ")

    def test_web_client_publish_permissions(self):
        client = hub_access.web_client(REPO, "discussions", local_owner=True, publish=True)
        self.assertTrue(client.publishing)

        with self.assertRaises(hub.PermissionDenied):
            hub_access.web_client(REPO, "discussions", local_owner=False, publish=True)

        self.box["hub_levels"] = {"issues": "read", "discussions": "off"}
        with self.assertRaises(hub.PermissionDenied):
            hub_access.web_client(REPO, "issues", local_owner=True, publish=True)
        with self.assertRaises(hub.PermissionDenied):
            hub_access.web_client(REPO, "discussions", local_owner=True, publish=True)

        self.box["hub_levels"] = {"issues": "write", "discussions": "write"}
        self.box["observe"] = True
        with self.assertRaises(hub.PermissionDenied):
            hub_access.web_client(REPO, "issues", local_owner=True, publish=True)

    def test_web_api_room_endpoints(self):
        server = create_server(home=self.tmp / ".agent_mail", port=0, quiet=True)
        base = f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()

        def post(path, payload, *, status=200, headers=None):
            hdrs = {"Content-Type": "application/json", "Origin": base, "X-Amail": "room"}
            if headers:
                hdrs.update(headers)
            req = urllib.request.Request(base + path, data=json.dumps(payload).encode(), headers=hdrs)
            try:
                res = urllib.request.urlopen(req, timeout=4)
            except urllib.error.HTTPError as err:
                res = err
            with res:
                raw = res.read().decode()
                self.assertEqual(res.code, status, raw)
                return json.loads(raw)

        # Reject missing X-Amail header
        post("/api/room/repos", {}, status=403, headers={"X-Amail": "wrong"})

        repos = post("/api/room/repos", {})["repos"]
        self.assertEqual(repos[0]["alias"], "work")

        listed = post("/api/room/list", {"repo": "work", "kind": "discussions"})
        self.assertEqual(listed["items"][0]["number"], 3)

        detail_by_url = post("/api/room/detail", {"url": f"{URL}/discussions/3"})
        self.assertEqual(detail_by_url["number"], 3)

        detail_by_coords = post("/api/room/detail", {"repo": REPO, "kind": "issues", "number": 7})
        self.assertEqual(detail_by_coords["number"], 7)

        mem = post("/api/room/membership", {"repo": REPO, "kind": "discussions", "number": 3, "status": "joined", "reason": "ui"})
        self.assertTrue(mem["ok"])
        self.assertEqual(mem["membership"]["status"], "joined")
        self.assertEqual(mem["membership"]["decided_by"], "human")

        commented = post("/api/room/comment", {"url": f"{URL}/discussions/3", "body": "Hello from Web UI"})
        self.assertTrue(commented["ok"])
        self.assertIn("#discussioncomment-", commented["url"])

        # Read-only hub_levels blocks comment with 403
        self.box["hub_levels"]["discussions"] = "read"
        post("/api/room/comment", {"url": f"{URL}/discussions/3", "body": "Denied"}, status=403)

    def test_cli_room_subcommands(self):
        def run_cli(*args, stdin_text=""):
            out = io.StringIO()
            with redirect_stdout(out), patch("sys.stdin", io.StringIO(stdin_text)):
                code = cli.main(["room", *args])
            self.assertEqual(code, 0, out.getvalue())
            return json.loads(out.getvalue())

        repos = run_cli("repos", "--json")
        self.assertEqual(repos["repos"][0]["alias"], "work")

        listed = run_cli("list", "work", "--kind", "discussions", "--json")
        self.assertEqual(listed["items"][0]["number"], 3)

        shown = run_cli("show", f"{URL}/issues/7", "--json")
        self.assertEqual(shown["number"], 7)

        joined = run_cli("join", REPO, "discussions", "3", "--by", "router:agy", "--reason", "matched", "--assign", "sid-1")
        self.assertEqual(joined["membership"]["status"], "joined")
        self.assertEqual(joined["membership"]["assigned_sid"], "sid-1")

        commented = run_cli("comment", REPO, "discussions", "3", "--body-file", "-", stdin_text="CLI reply")
        self.assertTrue(commented["ok"])
        self.assertIn("#discussioncomment-", commented["url"])

        muted = run_cli("mute", f"{URL}/issues/7", "--by", "router:agy", "--reason", "unrelated")
        self.assertEqual(muted["membership"]["status"], "muted")

        synced = run_cli("sync", "work")
        self.assertEqual(synced["repo"], REPO)

    def test_room_router_triage_updates_dedup_and_self_wake(self):
        fake_sessions = {"sid-router-1": {"role": "router", "workspace": "/tmp/ws", "origin": "desktop"}}
        fake_reg = MagicMock()
        fake_reg.sessions.return_value = fake_sessions

        # Explicit @agy mentions trigger router triage/activity wakeup; unmentioned items only notify human.
        self.state["disc_comments"][3][0]["body"] = "Hey @agy, should router join?"
        self.state["issue_comments"][7][0]["body"] = "Ping @agy for triage."

        scheduler = room_router.RoomRouterScheduler(interval=60.0)
        with patch.object(team_desktop, "registry", return_value=fake_reg), \
                patch.object(room_router.mailbox_events, "notify"), \
                patch.object(agy_desktop, "send_turn", return_value="completed") as send_turn:
            # First tick discovers discussion #3 and issue #7 with @agy -> dispatches triage for both.
            r1 = scheduler.tick(self.box)
            self.assertEqual(r1["triage"], 2)
            self.assertEqual(r1["updates"], 0)
            self.assertEqual(send_turn.call_count, 1)
            batched_prompt = send_turn.call_args_list[0].args[2]
            self.assertIn("amail room join", batched_prompt)
            self.assertIn("#3", batched_prompt)
            self.assertIn("#7", batched_prompt)

            # Throttled second tick returns None without force.
            self.assertIsNone(scheduler.tick(self.box))

            # Forced tick sees already-dispatched items -> 0 dispatches (dedup).
            send_turn.reset_mock()
            r2 = scheduler.tick(self.box, force=True)
            self.assertEqual((r2["triage"], r2["updates"]), (0, 0))
            send_turn.assert_not_called()

            # Router joins discussion #3 with assigned_sid, then posts a self comment -> must NOT self-wake.
            github_rooms.set_membership(
                REPO, "discussions", 3, "joined", decided_by="router:agy", assigned_sid="sid-router-1"
            )
            github_rooms.post_comment(REPO, "discussions", 3, "Self comment")
            r3 = scheduler.tick(self.box, force=True)
            self.assertEqual(r3["updates"], 0)
            send_turn.assert_not_called()

            # External colleague adds another comment -> wakes assigned session with activity prompt!
            self.state["disc_comments"][3].append({
                "url": f"{URL}/discussions/3#discussioncomment-99",
                "body": "Follow-up from colleague",
                "author": {"login": "alice"},
            })
            self.state["discussions"][0]["comments"]["totalCount"] += 1
            self.state["discussions"][0]["updatedAt"] = "2026-12-29T13:00:00Z"
            r4 = scheduler.tick(self.box, force=True)
            self.assertEqual(r4["updates"], 1)
            self.assertEqual(send_turn.call_count, 1)
            self.assertIn("amail room show", send_turn.call_args.args[2])

            # Next tick does not re-notify same activity key.
            send_turn.reset_mock()
            r5 = scheduler.tick(self.box, force=True)
            self.assertEqual(r5["updates"], 0)
            send_turn.assert_not_called()

    def test_room_router_busy_desktop_retries_next_tick_and_codex_fallback(self):
        self.box.pop("agy_router")
        self.box["codex_router"] = {"identity": "codex@bob", "router": "sid-codex-1"}
        self.state["disc_comments"][3][0]["body"] = "Please check @codex"
        self.state["issue_comments"][7][0]["body"] = "Need @codex here"
        fake_sessions = {"sid-codex-1": {"role": "router", "workspace": "/tmp/ws", "origin": "desktop"}}
        fake_reg = MagicMock()
        fake_reg.sessions.return_value = fake_sessions

        scheduler = room_router.RoomRouterScheduler(interval=0.0)
        with patch.object(team_desktop, "registry", return_value=fake_reg), \
                patch.object(room_router.mailbox_events, "notify"), \
                patch.object(team_delivery, "_codex_turn", return_value="waiting") as codex_turn:
            r1 = scheduler.tick(self.box, force=True)
            self.assertEqual(r1["triage"], 0)
            self.assertEqual(codex_turn.call_count, 1)

        with patch.object(team_desktop, "registry", return_value=fake_reg), \
                patch.object(room_router.mailbox_events, "notify"), \
                patch.object(team_delivery, "_codex_turn", return_value="completed") as codex_turn:
            r2 = scheduler.tick(self.box, force=True)
            self.assertEqual(r2["agent"], "codex")
            self.assertEqual(r2["triage"], 2)


if __name__ == "__main__":
    unittest.main()
