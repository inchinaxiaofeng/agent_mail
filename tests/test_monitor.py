from __future__ import annotations

import contextlib
import io
import tempfile
import time
import unittest
from typing import List

from agent_mail.monitor import main as monitor_main
from agent_mail.monitor import (
    OWNER_STALE_SECONDS,
    format_event,
    mark_owned,
    new_messages,
    owned_threads,
    resolve_threads,
)
from agent_mail.store import MailStore


class TestMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MailStore(home=self.tmp.name, node="n1")
        self.store.init()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def send(self, **kw):
        return self.store.send_message(**kw)

    def test_reports_only_replies_in_watched_thread_once(self) -> None:
        mine = self.send(from_agent="cc", to=["agy"], subject="handoff", body="b", msg_type="handoff")
        other = self.send(from_agent="cc", to=["agy"], subject="other", body="b", msg_type="handoff")
        seen: set = set()
        self.assertEqual(new_messages(self.store, "cc", [mine["thread_id"]], None, seen), [])

        self.send(from_agent="agy", to=["cc"], subject="Re: other", body="r", reply_to=other["id"])
        reply = self.send(from_agent="agy", to=["cc"], subject="Re: handoff", body="r", reply_to=mine["id"])

        batch = new_messages(self.store, "cc", [mine["thread_id"]], None, seen)
        self.assertEqual([m["id"] for m in batch], [reply["id"]])
        self.assertIn("Re: handoff", format_event(batch[0]))
        self.assertEqual(new_messages(self.store, "cc", [mine["thread_id"]], None, seen), [])

    def test_reading_does_not_hide_a_message_only_ack_does(self) -> None:
        a = self.send(from_agent="agy", to=["cc"], subject="a", body="b")
        b = self.send(from_agent="codex", to=["cc"], subject="b", body="b")
        self.store.mark_messages("cc", [a["id"]], read=True)
        self.store.mark_messages("cc", [b["id"]], ack=True)
        batch = new_messages(self.store, "cc", [], None, set())
        self.assertEqual([m["id"] for m in batch], [a["id"]])

    def run_once(self) -> List[str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(monitor_main(["--as", "cc", "--once", "--sync-every", "0",
                                           "--interval", "0", "--home", self.tmp.name]), 0)
        return out.getvalue().splitlines()

    def test_rearm_does_not_repeat_and_first_run_skips_history(self) -> None:
        old = self.send(from_agent="agy", to=["cc"], subject="old", body="b")
        self.store.mark_messages("cc", [old["id"]], read=True)  # seen under the old rule
        first = self.send(from_agent="agy", to=["cc"], subject="first", body="b")

        lines = self.run_once()
        self.assertEqual(len(lines), 1)
        self.assertIn(first["id"][:12], lines[0])

        second = self.send(from_agent="agy", to=["cc"], subject="second", body="b")
        lines = self.run_once()  # a fresh process, like a re-armed Monitor
        self.assertEqual(len(lines), 1)
        self.assertIn(second["id"][:12], lines[0])

    def test_inbox_mode_skips_live_owned_threads_until_stale(self) -> None:
        mine = self.send(from_agent="cc", to=["agy"], subject="handoff", body="b")
        thread = resolve_threads(self.store, "cc", [mine["thread_id"][:12]])
        self.assertEqual(thread, [mine["thread_id"]])
        mark_owned(self.store, "cc", thread)

        reply = self.send(from_agent="agy", to=["cc"], subject="Re", body="r", reply_to=mine["id"])
        outside = self.send(from_agent="human", to=["cc"], subject="new", body="b")
        seen: set = set()

        batch = new_messages(self.store, "cc", [], None, seen, owned_threads(self.store, "cc"))
        self.assertEqual([m["id"] for m in batch], [outside["id"]])

        later = time.time() + OWNER_STALE_SECONDS + 1
        batch = new_messages(self.store, "cc", [], None, seen, owned_threads(self.store, "cc", now=later))
        self.assertEqual([m["id"] for m in batch], [reply["id"]])


if __name__ == "__main__":
    unittest.main()
