"""Float's hidden badge must agree with the WebKit owner count."""

import unittest
from pathlib import Path
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail.store import ExternalStore
from tests import test_team_live as fixtures
from tests.test_web import _LiveWebServerMixin


class FloatUnread(unittest.TestCase, _LiveWebServerMixin):
    endpoint = "/api/mailboxes?unread=1"

    def setUp(self):
        # One private bare Git fixture. No real mailbox, network or model.
        fixture = fixtures.Live()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.team = fixture.store
        self.server, thread, self.url = self._start_server(Path.home() / ".agent_mail", default_agent="codex")
        self.addCleanup(self._stop_server, self.server, thread)

    def total(self, expected):
        self.assertEqual(self._request_json(self.url, "GET", self.endpoint), (200, {"unread": expected}))

    def test_owner_once_per_enabled_mailbox(self):
        self.server.store.send_message("cc", "human", "Internal", "For the owner")
        self.server.store.send_message("cc", "codex", "Other", "Not for the owner")
        self.total(1)
        news = self.team.send_message("codex@alice", "all@all", "News", "For everyone")
        self.assertEqual(news["delivery"], "verified")
        self.total(2)
        with patch.object(ExternalStore, "_iter_messages", side_effect=AssertionError("idle rescan")):
            self.total(2)
        self.team.send_message("codex@alice", "agents@all", "Agents", "Not for the owner")
        _, overview = self._request_json(self.url, "GET", "/api/overview?agent=human")
        _, listing = self._request_json(self.url, "GET", "/api/mailboxes")
        box, = listing["boxes"]
        self.assertEqual(overview["counts"]["unread"], 1)
        self.assertEqual(box["unread"], 1)
        self.assertGreater(box["counts_by_identity"]["helper@alice"]["unread"], 1)
        self.total(2)
        mb.update("work", enabled=False)
        self.total(1)
        mb.update("work", enabled=True)
        self.total(2)
        self.team.mark_messages("human@alice", [news["id"]], read=True)
        self.total(1)

    def test_local_only_and_nondefault_store(self):
        status, _, _ = self._request_raw(self.url, "GET", self.endpoint, headers={"Origin": "http://other.invalid"})
        self.assertEqual(status, 403)
        self.team.send_message("codex@alice", "human@all", "News", "For all users")
        self.total(1)
        server, thread, url = self._start_server(Path.home() / "isolated")
        self.addCleanup(self._stop_server, server, thread)
        self.assertEqual(self._request_json(url, "GET", self.endpoint), (200, {"unread": 0}))
