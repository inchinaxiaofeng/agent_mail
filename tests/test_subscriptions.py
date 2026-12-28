"""Real local discovery storage and host events, with deterministic GitHub reads."""

import io
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_mail import board, cli, hub
from agent_mail import discovery as d
from agent_mail import subscriptions as s
from agent_mail.store import ValidationError
from tests import test_coordination as fixture
from tests.test_hub import REPO, URL


class Watches(unittest.TestCase):
    def setUp(self):
        fixture.Board.setUp(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = str(Path(tmp.name).resolve())
        env = patch.dict(os.environ, HOME=self.cwd, USERPROFILE=self.cwd)
        env.start()
        self.addCleanup(env.stop)
        self.rows.append(fixture.note(1, "baseline"))

    def subscribe(self, key="path", enable=True, agent="codex"):
        return s.change(d.database, REPO, agent, self.cwd, 3, "bob", key, enable)

    def emit(self, event="UserPromptSubmit", agent="codex"):
        return d.hook(agent, {"cwd": self.cwd, "hook_event_name": event, "session_id": "quiet-1"})

    def sync(self):
        return d.sync(REPO, manual=True)["updates"]

    def test_latest_only_once_for_each_selected_scope(self):
        self.assertEqual(self.subscribe()["historical"], 0)
        self.assertTrue(self.subscribe()["existing"])
        self.subscribe(agent="cc")
        self.assertFalse(self.emit())
        for n in range(2, 7):
            self.rows.append(fixture.note(n, "change-" + str(n), n - 1))
            self.client.reset_mock()
            self.assertEqual(self.sync()["changed"], 2)
            self.assertEqual(self.client.call_count, 1)
            self.assertFalse(self.emit("Stop"))
        with patch.object(hub, "request", side_effect=AssertionError) as net:
            with ThreadPoolExecutor(max_workers=2) as pool:
                cards = list(pool.map(lambda _: self.emit(), range(2)))
            self.assertEqual(sum(bool(c) for c in cards), 1)
            self.assertEqual(str(cards).count("change-6"), 1)
            self.assertNotIn("change-5", str(cards))
            self.assertIn("change-6", str(self.emit(agent="cc")))
            self.assertFalse(self.emit())
            net.assert_not_called()
        self.sync()
        self.assertFalse(self.emit())

    def test_withdrawal_wins_other_author_and_fork_are_quiet(self):
        self.subscribe()
        self.rows.extend([fixture.note(2, "other", login="sam"), fixture.note(3, "obsolete", 1)])
        self.sync()
        self.rows.extend(
            [fixture.note(4, "fork", 1), fixture.note(5, "no longer valid", 3, op="withdraw")]
        )
        self.sync()
        card = str(self.emit())
        self.assertIn("撤回", card)
        for text in ("other", "fork", "obsolete"):
            self.assertNotIn(text, card)
        self.assertFalse(self.emit())

    def test_backoff_no_stale_prompt_recover_once(self):
        self.subscribe()
        self.rows.append(fixture.note(2, "latest", 1))
        self.sync()
        with patch.object(board, "snapshot", side_effect=ValidationError("offline")) as net:
            self.assertEqual(self.sync()["failed"], 1)
            self.assertEqual(self.sync()["checked"], 0)
            self.assertEqual(net.call_count, 1)
        self.assertFalse(self.emit())
        self.assertIsNone(d.inbox(REPO, "codex", self.cwd)["subscriptions"][0]["summary"])
        with patch.object(d.time, "time", return_value=d.time.time() + 400):
            d.background()
            self.assertNotIn("url body", self.client.call_args.args[2]["query"])
            self.assertIn("latest", str(self.emit()))
            self.assertFalse(self.emit())

    def test_deleted_history_or_edited_head_suppresses_pending(self):
        self.subscribe()
        self.rows.append(fixture.note(2, "pending", 1))
        self.sync()
        self.rows[1]["lastEditedAt"] = "now"
        with patch.object(d.time, "time", return_value=d.time.time() + 210):
            d.background()
            self.assertFalse(self.emit())
        self.rows[:] = [fixture.note(3, "replacement")]
        with patch.object(d.time, "time", return_value=d.time.time() + 700):
            self.assertEqual(self.sync()["failed"], 1)
            self.assertFalse(self.emit())

    def test_late_refresh_does_not_revive_subscription(self):
        self.subscribe()
        self.rows.append(fixture.note(2, "latest", 1))
        read = board.snapshot

        def cancel(*args, **kwargs):
            self.assertEqual(self.sync()["checked"], 0)
            self.assertEqual(self.subscribe(enable=False)["removed"], 1)
            return read(*args, **kwargs)

        with patch.object(board, "snapshot", side_effect=cancel):
            self.assertEqual(self.sync()["changed"], 0)
        self.assertEqual(d.sync(REPO), {"following": False})
        self.assertFalse(self.emit())

    def test_both_sources_share_budget_and_unfollow_keeps_subscription(self):
        self.rows.append(fixture.note(2, "old", key="speed"))
        self.subscribe()
        self.subscribe("speed")
        self.rows.extend([fixture.note(3, "alpha", 1), fixture.note(4, "bravo", 2, key="speed")])
        self.sync()
        src = "issues:" + REPO
        with patch.object(d, "page", return_value=("R", [], None)):
            d.follow(src, "codex", self.cwd)
        with d.database() as db:
            for n in (11, 12):
                db.execute(
                    "INSERT INTO topics(fid,node,num,title,summary,created) VALUES(1,?,?,?,'',?)",
                    (str(n), n, "issue-" + str(n), n),
                )
        card = str(self.emit("SessionStart"))
        self.assertIn("alpha", card)
        self.assertIn("issue-11", card)
        self.assertIn("另有 2 条", card)
        self.assertNotIn("bravo", card)
        self.assertFalse(self.emit())
        d.unfollow(src, "codex", self.cwd)
        card = str(self.emit())
        self.assertIn("bravo", card)
        self.assertNotIn("issue-12", card)
        self.assertFalse(self.emit())

    def test_issue_cli_and_new_topic_no_backfill(self):
        topics = []

        def issue(path, token, payload, **kw):
            self.assertFalse(kw.get("writing"))
            query = payload["query"]
            if "on Issue{" in query:
                return {
                    "data": {
                        "nodes": [dict(topics[0], repository={"id": "R"}, bodyText="new topic")]
                    }
                }
            group = {"nodes": topics, "pageInfo": {"hasNextPage": False}}
            if "isMinimized" in query:
                self.assertIn("issue(number:", query)
                nodes = [
                    dict(row, url=URL + "/issues/3#issuecomment-" + str(i + 1))
                    for i, row in enumerate(self.rows)
                ]
                group = {
                    "nodes": nodes,
                    "totalCount": len(nodes),
                    "pageInfo": {"hasNextPage": False},
                }
            return {
                "data": {
                    "repository": {
                        "id": "R",
                        "nameWithOwner": REPO,
                        "issues": group,
                        "issue": {
                            "id": "I",
                            "number": 3,
                            "url": URL + "/issues/3",
                            "comments": group,
                        },
                    }
                }
            }

        self.client.side_effect = issue

        def run(op, *args):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "discover",
                        op,
                        REPO,
                        *args,
                        "--source",
                        "issues",
                        "--agent",
                        "codex",
                        "--workspace",
                        self.cwd,
                    ]
                )
            self.assertEqual(rc, 0, out.getvalue())

        run("follow")
        topics.append(
            {
                "number": 3,
                "title": "idea",
                "id": "I",
                "url": URL + "/issues/3",
                "createdAt": "2026-12-27T00:00:00Z",
            }
        )
        d.sync(REPO, manual=True)
        self.assertIn("new topic", str(self.emit()))
        args = ("3", "--by", "bob", "--key", "path")
        run("subscribe", *args)
        self.assertFalse(self.emit())
        self.rows.append(fixture.note(2, "issue update", 1))
        self.sync()
        self.assertIn("issue update", str(self.emit()))
        self.assertFalse(self.emit())
        run("unsubscribe", *args)
        run("unfollow")
        self.assertEqual(d.sync(REPO), {"following": False})

    def test_web_revision_race_and_private_list(self):
        req = {
            "repo": REPO,
            "source": "discussions",
            "op": "subscribe",
            "by": "bob",
            "number": 3,
            "key": "path",
            "rev": 1,
        }
        self.rows.append(fixture.note(2, "newer", 1))
        with self.assertRaisesRegex(ValidationError, "新版本"):
            d.web_local(req)
        self.assertEqual(d.web_local({**req, "rev": 2})["subscriptions"][0]["rev"], 2)
        self.rows.append(fixture.note(3, "human-only", 2))
        self.sync()
        self.assertFalse(self.emit())
        self.assertIn(
            "human-only", str(d.web_local({"repo": REPO, "source": "discussions", "op": "inbox"}))
        )

    def test_automatic_sync_filters_fourteen_unrelated_comments(self):
        self.subscribe()
        self.rows.extend(fixture.note(n, "noise", key="other-" + str(n)) for n in range(2, 16))
        now = d.time.time()
        with patch.object(d.time, "time", return_value=now + 190):
            d.background()
            self.assertFalse(self.emit())
        self.rows.append(fixture.note(16, "only-target", 1))
        with patch.object(d.time, "time", return_value=now + 380):
            d.background()
            card = str(self.emit())
            self.assertEqual(card.count("only-target"), 1)
            self.assertNotIn("noise", card)
            self.assertFalse(self.emit())

    def test_web_cannot_target_agent_or_publish(self):
        for extra in (
            {"agent": "agy"},
            {"workspace": self.cwd},
            {"op": "publish"},
            {"source": "branches"},
        ):
            with self.assertRaises(ValidationError):
                d.web_local({"op": "follow", "repo": REPO, "source": "issues", **extra})
        self.client.assert_not_called()


class Tokens(unittest.TestCase):
    def test_segmented_tokens_no_header_injection(self):
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b"{}"
            self.assertEqual(hub.request("graphql", "ghs_unit.value-other"), {})
            for value in ("a\r\nb", "a b", "a" * 8193, "ok\n", "a:b"):
                with self.assertRaises(ValidationError):
                    hub.request("graphql", value)
            self.assertEqual(opener.call_count, 1)
