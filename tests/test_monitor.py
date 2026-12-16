from __future__ import annotations

import tempfile
import unittest

from agent_mail.monitor import format_event, new_messages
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

    def test_no_thread_filter_reports_all_unread(self) -> None:
        a = self.send(from_agent="agy", to=["cc"], subject="a", body="b")
        b = self.send(from_agent="codex", to=["cc"], subject="b", body="b")
        self.store.mark_messages("cc", [a["id"]], read=True)
        batch = new_messages(self.store, "cc", [], None, set())
        self.assertEqual([m["id"] for m in batch], [b["id"]])


if __name__ == "__main__":
    unittest.main()
