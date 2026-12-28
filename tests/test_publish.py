"""Local bare Git. No GitHub requests or production identities."""

import json
import os
import subprocess
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail import publish, team_client
from agent_mail.exchange import Exchange, VisibilityRateLimit
from agent_mail.store import ValidationError
from tests import test_team_live as fixtures


class Batch(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Live()
        self.window = publish.WINDOW
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        # The fixture skips collection time for its bootstrap announcement only.
        self.store, self.box = fixture.store, fixture.box
        self.tmp = self.store.tmp_dir
        self.ex = Exchange(self.box, self.store)
        self.clock = self.tmp / publish.CLOCK
        self.calls = Counter()
        original = Exchange.git

        def record(ex, *args, **kw):
            self.calls[args[0]] += 1
            return original(ex, *args, **kw)

        for change in (
            patch.object(publish, "WINDOW", self.window),
            patch.object(Exchange, "git", record),
        ):
            change.start()
            self.addCleanup(change.stop)

    def send(self, who="human"):
        return mb.open_box(self.box).send_message(
            who + "@alice", "all@all", "Test", "Body"
        )

    def queue(self):
        return json.loads(self.ex.queue.read_text())

    def interrupt(self, who="human"):
        with (
            patch.object(publish, "_wait", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            self.send(who)

    def due(self):
        self.store._atomic_write_json(
            self.clock, dict(json.loads(self.clock.read_text()), due=time.time() - 1)
        )

    def test_burst(self):
        self.assertEqual(publish.WINDOW, 10)
        self.check_burst(10)

    def test_scope_guard_runs_under_lock_before_recovery_or_flush(self):
        from agent_mail.sync import _exclusive_lock, _sync_lock

        with _sync_lock(self.store.home):
            msg = self.store._send_locked("human@alice", "all@all", "Test", "Body")
        self.assertEqual(msg["delivery"], "buffered")
        queued = self.queue()
        calls = []

        def guard():
            with self.assertRaises(TimeoutError):
                with _exclusive_lock(self.tmp / "sync.lock", timeout=0):
                    self.fail("guard ran outside the sync lock")
            calls.append("locked")
            raise ValidationError("scope changed")

        with (patch.object(publish, "_wait"),
              patch.object(mb, "recover_intent") as recover,
              patch.object(publish, "flush_locked") as flush):
            result = publish.finish(self.store, msg, before_publish=guard)
        self.assertEqual(calls, ["locked"])
        self.assertEqual(result["delivery"], "pending")
        self.assertEqual(self.queue(), queued)
        recover.assert_not_called()
        flush.assert_not_called()

    def test_token_burst(self):
        with patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"):
            self.check_burst(2)

    def check_burst(self, window):
        first = time.monotonic()
        with (
            patch("agent_mail.exchange.private") as check,
            ThreadPoolExecutor(6) as pool,
        ):
            results = list(pool.map(self.send, ["human", "codex", "helper"] * 2))
        elapsed = time.monotonic() - first
        self.assertGreaterEqual(elapsed, window)
        self.assertEqual(len({r["id"] for r in results}), 6)
        self.assertTrue(
            all(r["delivery"] == "verified" and "queued_blob" not in r for r in results)
        )
        self.assertEqual(self.queue(), {})
        self.assertEqual(
            (
                self.calls["commit-tree"],
                self.calls["push"],
                self.calls["fetch"],
                check.call_count,
            ),
            (1, 1, 2, 1),
        )
        self.assertEqual(self.calls["ls-remote"], 0)
        tip = self.ex.inspect(self.ex.head())
        for r in results:
            self.assertEqual(sum(r["id"] in path for path in tip), 1)

    def test_first_sender_sets_deadline_across_credential_changes(self):
        with patch("agent_mail.publish.time", wraps=time) as clock:
            clock.time.return_value = 1000
            self.interrupt()
            self.assertEqual(publish.delay(self.tmp, 1000), 10)
            with patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"):
                clock.time.return_value = 1001
                self.interrupt("helper")
                self.assertEqual(publish.delay(self.tmp, 1001), 9)
                clock.time.return_value = 1010
                self.assertEqual(mb.sync(self.box)["published"], 2)
                self.interrupt()
                self.assertEqual(publish.delay(self.tmp, 1010), 2)
            clock.time.return_value = 1011
            self.interrupt("codex")
            self.assertEqual(publish.delay(self.tmp, 1011), 1)

    def test_token_failures_keep_original_backoff(self):
        with (
            patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"),
            patch("agent_mail.publish.time", wraps=time) as clock,
            patch.object(Exchange, "run", side_effect=OSError("offline")) as attempt,
        ):
            clock.time.return_value = 1000
            self.interrupt()
            for now, wait in [(1002, 10), (1012, 20)]:
                clock.time.return_value = now
                with self.assertRaises(OSError):
                    mb.sync(self.box)
                self.assertEqual(publish.delay(self.tmp, now), wait)
                clock.time.return_value = now + 5
                self.assertEqual(mb.sync(self.box)["pending"], 1)
            self.assertEqual(attempt.call_count, 2)

    def test_deadline_restart_and_idle(self):
        self.interrupt()
        clock = self.clock.read_bytes()
        self.interrupt("helper")
        self.assertEqual(clock, self.clock.read_bytes())
        self.assertEqual(mb.sync(self.box)["pending"], 2)
        self.assertFalse(self.calls)
        (self.tmp / "last-sync.json").touch()
        self.due()
        self.assertTrue(team_client._due(self.box, ["work"], time.time()))
        self.assertEqual(team_client.run(once=True, live=["work"]), 0)
        self.assertEqual(self.queue(), {})
        self.assertEqual(self.calls["push"], 1)
        self.assertFalse(self.clock.exists())
        self.calls.clear()
        with patch("agent_mail.exchange.private") as check:
            team_client.refresh("work")
            check.assert_not_called()
        self.assertEqual(self.calls, {"ls-remote": 1})

    def test_visibility_cooldown(self):
        self.check_visibility_cooldown()

    def test_token_visibility_cooldown(self):
        with patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"):
            self.check_visibility_cooldown()

    def check_visibility_cooldown(self):
        self.interrupt()
        self.due()
        until = time.time() + 300
        with patch(
            "agent_mail.exchange.private", side_effect=VisibilityRateLimit(until)
        ) as private:
            with self.assertRaises(VisibilityRateLimit):
                mb.sync(self.box)
            # Restarted sender joins the durable queue without bypassing cooldown.
            other = self.send("helper")
            self.assertEqual(other["delivery"], "pending")
            queued = self.queue()
            self.assertIn(other["id"], queued)
            with self.assertRaises(VisibilityRateLimit):
                mb.sync(self.box)
            private.assert_called_once()
        self.assertEqual(self.calls["push"], 0)
        with (
            patch("agent_mail.exchange.time", wraps=time) as transport_time,
            patch("agent_mail.exchange.private") as check,
        ):
            # Never advance the process-wide monotonic ID generator during atomic writes.
            transport_time.time.return_value = until + 1
            self.assertEqual(mb.sync(self.box)["published"], 2)
            check.assert_called_once()
        self.assertEqual(self.calls["push"], 1)
        self.assertEqual(self.queue(), {})
        self.assertTrue(
            all(
                any(mid in path for path in self.ex.inspect(self.ex.head()))
                for mid in queued
            )
        )

    def test_other_writer_wins_lease(self):
        self.interrupt()
        self.interrupt("codex")
        queued = self.queue()
        self.due()
        original = Exchange.commit
        other = []

        def race(ex, base, added):
            def git(*args):
                return subprocess.check_output(
                    ["git", "--git-dir=" + ex.url, *args],
                    text=True,
                    env=dict(
                        os.environ,
                        GIT_AUTHOR_NAME="Test",
                        GIT_COMMITTER_NAME="Test",
                        GIT_AUTHOR_EMAIL="test@example.org",
                        GIT_COMMITTER_EMAIL="test@example.org",
                    ),
                ).strip()

            tip = git(
                "commit-tree",
                git("rev-parse", base + "^{tree}"),
                "-p",
                base,
                "-m",
                "concurrent",
            )
            git("update-ref", "refs/heads/main", tip, base)
            other.append(tip)
            return original(ex, base, added)

        with (
            patch.object(Exchange, "commit", race),
            self.assertRaisesRegex(ValidationError, "push"),
        ):
            mb.sync(self.box)
        self.assertEqual(self.queue(), queued)
        self.assertEqual(json.loads(self.clock.read_text())["failures"], 1)
        self.assertEqual(mb.sync(self.box)["pending"], 2)
        self.assertEqual(self.calls["push"], 1)
        self.due()
        self.assertEqual(mb.sync(self.box)["published"], 2)
        self.assertEqual(self.ex.git("rev-parse", self.ex.head() + "^"), other[0])
        self.assertEqual(self.queue(), {})

    def test_lost_receipt(self):
        self.interrupt()
        self.interrupt("helper")
        self.due()
        ids = self.queue()
        original = Exchange.commit

        def lost(ex, *args):
            original(ex, *args)
            raise OSError("connection closed")

        with patch.object(Exchange, "commit", lost), self.assertRaises(OSError):
            mb.sync(self.box)
        self.assertEqual(self.queue(), ids)
        self.due()
        self.assertEqual(mb.sync(self.box)["published"], 0)
        self.assertEqual(self.calls["push"], 1)
        self.assertEqual(self.queue(), {})

    def test_read_cadence(self):
        last = self.tmp / "last-sync.json"
        last.touch()
        now = last.stat().st_mtime
        active = self.tmp / "live-reply"
        active.touch()
        os.utime(active, (now, now))
        delay = team_client._delay
        self.assertEqual(delay(self.box, ["work"], now + 15), 5)
        self.assertEqual(delay(self.box, ["work"], now + 20), 0)
        self.assertEqual(delay(self.box, [], now + 20), 160)
        os.utime(last, (now + 170, now + 170))
        self.assertAlmostEqual(delay(self.box, ["work"], now + 180), 170, places=4)

    def test_unchanged_tip_reuses_only_a_verified_profile_for_this_store(self):
        anchor = self.tmp / "verified.json"
        state = json.loads(anchor.read_text())
        self.assertTrue(self.box["auto_profile"])
        with patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"), patch.object(
            team_client.team, "directory", wraps=team_client.team.directory
        ) as scan, patch.object(team_client.team, "announce", side_effect=AssertionError):
            for _ in range(2):
                self.assertEqual(team_client._refresh_remote("work")["received"], 0)
            scan.assert_not_called()
            for index, delta in enumerate(({"keys": {}}, {"verified_store": "other"}), 1):
                self.store._atomic_write_json(anchor, {**state, **delta})
                team_client._refresh_remote("work")
                self.assertEqual(scan.call_count, index)

    def test_token_live_cadence(self):
        delay = team_client._delay
        last = self.tmp / "last-sync.json"
        last.touch()
        now = last.stat().st_mtime
        with patch.dict(os.environ, AMAIL_TOKEN_WORK="scoped"):
            os.utime(self.ex.anchor, (now - 180, now - 180))
            self.assertAlmostEqual(delay(self.box, ["work"], now + 1), 19, places=4)
            self.assertEqual(delay(self.box, ["work"], now + 20), 0)
            self.assertEqual(delay(self.box, ["other"], now + 20), 160)
            self.assertEqual(delay(self.box, [], now + 20, idle=60), 40)
            # A verified transfer is enough, even without an automated Live answer.
            os.utime(self.ex.anchor, (now, now))
            self.assertEqual(delay(self.box, ["work"], now + 4), 1)
            self.assertEqual(delay(self.box, ["work"], now + 5), 0)
            os.utime(last, (now + 179, now + 179))
            self.assertAlmostEqual(delay(self.box, ["work"], now + 181), 18, places=4)
            (self.tmp / "live-reply").touch()
            os.utime(self.tmp / "live-reply", (now + 179, now + 179))
            self.assertAlmostEqual(delay(self.box, ["work"], now + 181), 3, places=4)
        self.assertAlmostEqual(delay(self.box, ["work"], now + 181), 18, places=4)

    def test_no_permission_or_stale_receipt(self):
        self.interrupt()
        self.due()
        with (
            patch(
                "agent_mail.exchange.private", side_effect=ValidationError("no access")
            ),
            self.assertRaises(ValidationError),
        ):
            mb.sync(self.box)
        self.assertEqual(self.calls["push"], 0)
        self.assertTrue(self.queue())

        def lose_queue(_):
            self.store._atomic_write_json(self.ex.queue, {})

        with patch.object(publish, "_wait", lose_queue):
            self.assertEqual(self.send("codex")["delivery"], "pending")
        self.assertEqual(self.calls["push"], 0)
