"""Real temporary Git branches, signature verification and SQLite. No network/model."""

import copy
import subprocess
import time
import unittest
from unittest.mock import Mock, patch

from agent_mail import room_git as git
from agent_mail import room_live as live
from agent_mail import team_live
from agent_mail.store import ValidationError
from tests import test_team_live as fixture

URL = "https://github.com/owner/repo/issues/7"
TARGET, PEER = "codex@alice", "human@alice"
BODY = "/amail codex@alice\n10 minutes in seconds?"


class Rooms(unittest.TestCase):
    setUp = fixture.Live.setUp
    register = fixture.Live.register

    def sub(self, wake=True):
        live.subscription(
            self.box, URL, "subscribe", "live" if wake else "", PEER if wake else "",
            client="cli" if wake else None
        )

    def event(self, i=1):
        return {
            "request": git.signed(
                self.box, URL + "#issuecomment-" + str(i), TARGET, BODY
            ),
            "body": BODY,
        }

    def test_branch_signed_and_replay(self):
        feed = git.Feed(self.box)
        before = feed.git("ls-remote", feed.url, "refs/heads/main")
        self.sub()
        with patch.object(team_live, "_model", return_value="600 seconds") as model:
            self.assertEqual(feed.publish()["state"], "installed")
            e = self.event()
            self.assertEqual(feed.publish(e["request"])["state"], "requested")
            self.assertEqual(feed.publish(e["request"])["state"], "existing")
            self.assertEqual(live.scan(self.box)["results"], {})
            model.assert_not_called()
            base = feed.fetch()
            sha = feed.git("hash-object", "-w", "--stdin", data=git.encode(e))
            feed.git("read-tree", base)
            feed.git(
                "update-index", "--add", "--cacheinfo", "100644", sha, "ready/1.json"
            )
            head = feed.git(
                "commit-tree", feed.git("write-tree"), "-p", base, "-m", "fixture"
            )
            feed.git("push", feed.url, head + ":" + git.BRANCH)
            self.assertEqual(live.scan(self.box)["results"], {"draft": 1})
            self.assertEqual(live.scan(self.box)["results"], {})
            self.assertEqual(model.call_count, 1)
            self.assertEqual(model.call_args.args[1][0]["body"], BODY.split("\n")[1])
            self.assertEqual(before, feed.git("ls-remote", feed.url, "refs/heads/main"))
            self.assertEqual(
                live.subscription(self.box, URL)["signals"][0]["answer"], "600 seconds"
            )

    def test_quiet_by_default_and_stop(self):
        with patch.object(team_live, "_model") as model:
            self.assertEqual(live.consume(self.box, self.event(), 1), "inactive")
            self.sub(False)
            self.assertEqual(live.consume(self.box, self.event(), 1), "silent")
            self.sub()
            self.assertEqual(live.consume(self.box, self.event(), 1), "duplicate")
            live.subscription(self.box, URL, "unsubscribe")
            self.assertFalse(live.active(self.box))
            self.assertEqual(live.consume(self.box, self.event(2), 2), "inactive")
            model.assert_not_called()

    def test_bad_scope_and_mutation(self):
        self.sub()
        event = self.event()
        with patch.object(team_live, "_model") as model:
            for key, value in [
                ("store", "wrong"),
                ("issue", 8),
                ("sender", "human@eve"),
                ("signature", "fake"),
                ("sent", int(time.time()) - 3700),
                ("target", "codex@bob"),
                ("comment", 4),
            ]:
                bad = copy.deepcopy(event)
                bad["request"][key] = value
                try:
                    self.assertIn(live.consume(self.box, bad, 1), ("inactive", "other"))
                except (ValidationError, ValueError):
                    pass
            with self.assertRaises(ValidationError):
                live.consume(self.box, dict(event, body=BODY + " edited"), 1)
            model.assert_not_called()

    def test_ambiguous_invocation_is_not_repeated(self):
        self.sub()
        e = self.event()
        with patch.object(
            team_live, "_model", side_effect=subprocess.TimeoutExpired("model", 1)
        ) as model:
            with self.assertRaises(subprocess.TimeoutExpired):
                live.consume(self.box, e, 1)
            self.assertEqual(live.consume(self.box, e, 1), "duplicate")
            self.assertEqual(model.call_count, 1)
            self.assertEqual(
                live.subscription(self.box, URL)["signals"][0]["state"], "review"
            )

    def test_burst_and_expiry(self):
        self.sub()
        with patch.object(team_live, "_model", return_value="600") as model:
            for i in range(1, 4):
                self.assertEqual(live.consume(self.box, self.event(i), i), "draft")
            self.assertEqual(live.consume(self.box, self.event(4), 4), "limited")
            with live.dbopen() as db:
                db.execute("UPDATE receivers SET expires=1")
            self.assertEqual(live.consume(self.box, self.event(5), 5), "silent")
            self.assertEqual(model.call_count, 3)

    def test_disabled_live_receiver_stops_room_wake(self):
        self.sub()
        config, = fixture.td.live_receivers(fixture.td.VerifiedInbox(self.store))
        fixture.td.update_live_receiver(self.store, dict(
            client="cli", receiver=TARGET, session="live", version=config["version"], enabled=False, peers=config["peers"],
        ))
        with patch.object(team_live, "_model") as model:
            self.assertEqual(live.consume(self.box, self.event(), 1), "silent")
            with self.assertRaises(ValidationError):
                self.sub()
            model.assert_not_called()

    def test_legacy_wake_requires_separate_cli_subscription(self):
        with self.assertRaises(ValidationError):
            live.subscription(self.box, URL, "subscribe", "live", PEER)
        self.sub()
        with live.dbopen() as db:
            db.execute("UPDATE room_sub SET session='live'")
        row = live.subscription(self.box, URL)
        self.assertEqual((row["mode"], row["paused"]), ("silent", True))
        with patch.object(team_live, "_model") as model:
            self.assertEqual(live.consume(self.box, self.event(), 1), "silent")
            model.assert_not_called()
        self.sub()
        self.assertEqual(live.subscription(self.box, URL)["client"], "cli")

    def test_web_cannot_enable_wake(self):
        for op in ("ping", "wake", "check", "install"):
            with self.assertRaises(ValidationError):
                live.local(URL, op)
        self.assertEqual(live.local(URL, "subscribe")["mode"], "silent")
        self.assertEqual(live.local("", "list")["rooms"][0]["url"], URL)
        self.assertEqual(live.local(URL, "unsubscribe")["mode"], "off")
        self.assertEqual(
            live.local(URL.replace("owner", "another"), "subscribe")["mode"],
            "unavailable",
        )
        with self.assertRaises(ValidationError):
            live.subscription(self.box, URL, "subscribe", "live", "human@bob", client="cli")

    def test_no_subscription_no_poll(self):
        pool = Mock()
        live.Scheduler().tick(self.box, pool)
        pool.submit.assert_not_called()
        self.sub()
        sched = live.Scheduler()
        sched.tick(self.box, pool)
        pool.submit.return_value.done.return_value = False
        sched.tick(self.box, pool)
        pool.submit.assert_called_once_with(live.scan, self.box)

    def test_reject_malformed_or_receipt(self):
        for text in [
            "plain",
            "/amail codex@bob\nask",
            "/amail codex@alice\nOK",
            BODY + " token=abc",
        ]:
            with self.assertRaises(ValidationError):
                git.signed(self.box, URL + "#issuecomment-4", TARGET, text)

    def test_pre_subscription_event_and_untrusted_code(self):
        before = self.event()
        self.sub()
        with patch.object(team_live, "_model") as model:
            self.assertEqual(live.consume(self.box, before, 1), "inactive")
            self.assertEqual(
                live.consume(self.box, {"request": {"target": "codex@bob"}}, 4), "other"
            )
            model.assert_not_called()

    def test_no_second_worker_on_same_comment(self):
        from concurrent.futures import ThreadPoolExecutor

        self.sub()
        event = self.event()
        with (
            patch.object(team_live, "_model", return_value="600") as model,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(
                pool.map(lambda _: live.consume(self.box, event, 1), range(2))
            )
            self.assertCountEqual(results, ["draft", "duplicate"])
            self.assertEqual(model.call_count, 1)
