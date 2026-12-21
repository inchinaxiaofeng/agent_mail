"""Exercise the file listener without delivering to real chats."""
import importlib.util
from pathlib import Path
import select
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.test_codex_router import CONFIG, HUB, ALPHA

SCRIPT = Path(__file__).resolve().parents[1] / "skills/agent-mail/scripts/codex_events.py"
spec = importlib.util.spec_from_file_location("codex_events", SCRIPT)
events = importlib.util.module_from_spec(spec)
spec.loader.exec_module(events)


class EventTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        db = sqlite3.connect(self.home / "events.db")
        self.addCleanup(db.close)
        self.inbox = events.router.Inbox(self.home, db, CONFIG, self.home)
        self.store = self.inbox.store
        self.store.init()
        (self.home / "watch.local.json").write_text('{"agents":{"agy":{"enabled":true}}}')
        self.notifications = []
        context = patch.object(events, "private_server")
        self.server = context.start().return_value.__enter__.return_value
        self.addCleanup(context.stop)
        self.server.check.return_value = "previous"

    def send(self, subject="Alpha", **kwargs):
        return self.store.send_message("fixture", "codex", subject, "external data", **kwargs)["id"]

    def drain(self):
        return events.drain(self.inbox, "mock", self.notifications.append)

    @unittest.skipUnless(hasattr(select, "kqueue"), "macOS file events")
    def test_file_arrival_and_idle(self):
        with events.changes(self.store.messages_dir) as wait:
            self.assertFalse(wait(.05))
            mid = self.send()
            self.assertTrue(wait(1))
            self.drain()
            self.assertFalse(wait(.05))
            self.server.send.assert_called_once_with(ALPHA, "previous", events.NOTICE.format(mid=mid))
            self.assertEqual(self.store.list_inbox("codex", unread_only=True)[0]["id"], mid)

    def test_batches_and_owner(self):
        root = self.send()
        self.send("unknown", reply_to=root)
        for _ in range(9):
            self.send("unknown")
        self.drain()
        self.drain()
        targets = [call.args[0] for call in self.server.send.call_args_list]
        self.assertEqual(targets.count(ALPHA), 2)
        self.assertEqual(targets.count(HUB), 9)

    def test_busy_then_idle(self):
        self.send()
        self.server.check.side_effect = [events.Busy(), "previous"]
        self.assertEqual(self.drain(), 60)
        self.server.send.assert_not_called()
        self.assertIsNone(self.drain())
        self.server.send.assert_called_once()

    def test_busy_bounded(self):
        mid = self.send()
        self.server.check.side_effect = events.Busy()
        self.drain()
        with self.inbox.db as db:
            db.execute("UPDATE busy SET since=0")
        self.drain()
        self.drain()
        self.assertEqual(self.notifications, [mid])
        self.server.send.assert_not_called()

    def test_uncertain_no_resend(self):
        mid = self.send()
        self.server.send.side_effect = TimeoutError()
        with self.assertLogs(level="ERROR"):
            self.drain()
        self.drain()
        self.assertEqual(self.notifications, [mid])
        self.server.send.assert_called_once()

    def test_warning_requires_matching_turn(self):
        s = object.__new__(events.Server)
        s.cli, s.url = "mock", "unix:///test"
        result = subprocess.CompletedProcess([], 0, "", "already has an active writer")
        row = dict(id="new", status="completed", completedAt=1,
                   items=[dict(type="userMessage", content=[dict(text="expected")])])
        with patch.object(events.subprocess, "run", return_value=result), \
                patch.object(events.time, "sleep"), patch.object(s, "last", return_value=row), \
                self.assertLogs(level="WARNING"):
            s.send(HUB, "previous", "expected")
            with self.assertRaises(RuntimeError):
                s.send(HUB, "previous", "different")

    def test_incomplete_turn_is_busy(self):
        server = object.__new__(events.Server)
        server.rpc = lambda *args, **kwargs: {"thread": {
            "id": HUB, "cwd": "/test/Inbox", "status": {"type": "notLoaded"}}}
        server.last = lambda sid: {"status": "interrupted", "completedAt": None}
        with self.assertRaises(events.Busy):
            server.check(HUB, "Inbox")

    def test_inflight_crash_requires_review(self):
        mid = self.send()
        self.inbox.scan(now=100)
        with self.assertLogs(level="ERROR"):
            self.drain()
        self.assertEqual(self.notifications, [mid])
        self.server.send.assert_not_called()
