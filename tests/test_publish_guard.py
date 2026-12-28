"""Exercise the send guard against a temporary team mailbox and a local bare Git repo."""

import os
import time
import unittest
from copy import copy, deepcopy
from unittest.mock import Mock, patch

from agent_mail import mailboxes as mb
from agent_mail import publish
from agent_mail.exchange import Exchange
from agent_mail.store import ValidationError
from agent_mail.sync import _sync_lock
from tests import test_publish


class GuardedSend(unittest.TestCase):
    def setUp(self):
        self.batch = test_publish.Batch()
        self.batch.addCleanup = self.addCleanup
        self.batch.setUp()
        self.store, self.box = self.batch.store, self.batch.box
        self.initial = self.remote()

        # Skip real collection delays, leaving the sync lock, disk and Git intact.
        clock = patch.object(publish, "time", wraps=time)
        self.clock = clock.start().time
        self.addCleanup(clock.stop)
        self.clock.return_value = 1000
        wait = patch.object(publish, "_wait", side_effect=self.advance)
        self.wait = wait.start()
        self.addCleanup(wait.stop)

    def advance(self, seconds):
        self.clock.return_value += max(0, seconds)

    def remote(self):
        ex = self.batch.ex
        return set(ex.inspect(ex.head()))

    def assertOnlySent(self, *ids):
        self.assertEqual(self.batch.queue(), {})
        self.assertFalse((self.batch.tmp / "send-intent.json").exists())
        remote = self.remote()
        self.assertTrue(self.initial <= remote)
        added = remote - self.initial
        self.assertEqual({path.split("/")[1][:26] for path in added}, set(ids))
        self.assertEqual(len(added), len(ids))
        local = {"messages/" + path.name for path in self.store.messages_dir.glob("*.md")}
        self.assertEqual(local, {path for path in remote if path.startswith("messages/")})

    def send(self, guard):
        return self.store.send_message(
            "human@alice", "all@all", "Needs approval", "A", before_publish=guard
        )

    def test_other_sender_finishes_before_rejection(self):
        with _sync_lock(self.store.home):
            a = self.store._send_locked("human@alice", "all@all", "Needs approval", "A")
            b = self.store._send_locked("helper@alice", "all@all", "Approved", "B")
        aliases = [a]
        for clone in (copy, deepcopy):
            try:
                aliases.append(clone(a))
            except TypeError:
                pass  # Non-copyable tickets also prevent replay.
        sent = publish.finish(self.store, b)
        self.assertEqual(sent["delivery"], "verified")
        self.assertOnlySent(sent["id"])

        guard = Mock(side_effect=ValidationError("scope revoked"))
        result = publish.finish(self.store, a, before_publish=guard)
        guard.assert_called_once_with()
        self.assertEqual(result["delivery"], "rejected")

        # Neither dropping the callback nor offering a new one can revive A.
        approve = Mock(return_value=True)
        for draft in aliases:
            for callback in (None, approve):
                try:
                    replay = publish.finish(draft.store, draft, before_publish=callback)
                except ValidationError:
                    continue
                self.assertEqual(replay["delivery"], "rejected")
        approve.assert_not_called()
        self.advance(60)
        self.assertEqual(mb.sync(self.box)["published"], 0)
        self.assertOnlySent(sent["id"])

    def test_rejected_send_never_joins_a_retrying_batch(self):
        self.batch.interrupt("helper")
        approved, = self.batch.queue()
        with patch.object(Exchange, "run", side_effect=OSError("offline")):
            self.advance(60)
            with self.assertRaises(OSError):
                mb.sync(self.box)
        self.advance(60)
        result = self.send(lambda: False)
        self.assertEqual(result["delivery"], "rejected")
        self.assertEqual(list(self.batch.queue()), [approved])
        self.advance(60)
        self.assertEqual(mb.sync(self.box)["published"], 1)
        self.assertEqual(mb.sync(self.box)["published"], 0)
        self.assertOnlySent(approved)

    def test_guard_failure_and_interruption_leave_nothing_recoverable(self):
        broken = Mock(side_effect=RuntimeError("scope unavailable"))
        refused = self.send(broken)
        self.assertEqual(refused["delivery"], "rejected")
        self.assertNotIn("scope unavailable", str(refused))
        broken.assert_called_once_with()
        with self.assertRaises(SystemExit):
            self.send(Mock(side_effect=SystemExit))
        guard = Mock()
        with patch.object(publish, "_wait", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.send(guard)
        guard.assert_not_called()
        self.assertOnlySent()
        self.advance(60)
        self.assertEqual(mb.sync(self.box)["published"], 0)
        self.assertOnlySent()

    def test_later_batch_checks_approval_after_last_wait(self):
        # A waits in memory. B arrives just before A's deadline, so B's
        # collection window ends later. Authorization lapses in the gap.
        allowed = True
        other = []
        waits = []

        def overlap(seconds):
            nonlocal allowed
            waits.append(seconds)
            if not other:
                self.advance(seconds - 1)
                self.batch.interrupt("helper")
                other.extend(self.batch.queue())
                self.advance(1)
            else:
                allowed = False
                self.advance(seconds)

        with patch.object(publish, "_wait", side_effect=overlap):
            result = self.send(lambda: allowed)
        self.assertEqual(result["delivery"], "rejected")
        self.assertEqual(waits, [10, 9])
        self.assertEqual(len(other), 1)
        self.assertEqual(mb.sync(self.box)["published"], 1)
        self.assertOnlySent(*other)

    def test_read_only_during_wait_cannot_publish_after_restoring_access(self):
        def revoke(seconds):
            self.advance(seconds)
            mb.update(self.box["alias"], observe=True)

        with patch.object(publish, "_wait", side_effect=revoke):
            result = self.send(lambda: True)
        self.assertEqual(result["delivery"], "rejected")
        mb.update(self.box["alias"], observe=False)
        self.advance(60)
        self.assertEqual(mb.sync(self.box)["published"], 0)
        self.assertOnlySent()

    def test_rejected_reply_does_not_ack_or_bind_the_original(self):
        question = self.store.send_message(
            "human@alice", "codex@alice", "Question", "Q", msg_type="question", expects_reply=True
        )
        self.assertEqual(question["delivery"], "verified")
        self.store.on_saved = Mock()
        receipt = self.store.send_message(
            "codex@alice", "human@alice", "", "A", reply_to=question["id"],
            ack_reply_to=True, before_publish=lambda: False,
        )
        self.assertEqual(receipt["delivery"], "rejected")
        self.store.on_saved.assert_not_called()
        self.assertEqual(mb.sync(self.box)["published"], 0)
        original = self.store.read_message(question["id"], agent_id="codex@alice")
        self.assertFalse(original["is_acked"])
        self.assertFalse(original["is_read"])
        self.assertTrue(original["needs_reply"])
        self.assertOnlySent(question["id"])

    def test_approval_after_wait_under_lock(self):
        observations = []

        def approve():
            with (self.batch.tmp / "sync.lock").open("r+b") as probe:
                if os.name == "nt":
                    import msvcrt
                    with self.assertRaises(PermissionError):
                        msvcrt.locking(probe.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observations.append((self.wait.call_count, self.batch.queue()))

        sent = self.send(approve)
        self.assertEqual(observations, [(1, {})])
        self.assertEqual(sent["delivery"], "verified")
        self.assertOnlySent(sent["id"])

    def test_approved_send_can_retry_once_without_repeating_guard(self):
        approve = Mock(return_value=True)
        with patch.object(Exchange, "run", side_effect=OSError("offline")):
            sent = self.send(approve)
        self.assertEqual(sent["delivery"], "pending")
        self.assertEqual(list(self.batch.queue()), [sent["id"]])
        self.advance(60)
        self.assertEqual(mb.sync(self.box)["published"], 1)
        self.assertEqual(mb.sync(self.box)["published"], 0)
        approve.assert_called_once_with()
        self.assertOnlySent(sent["id"])
