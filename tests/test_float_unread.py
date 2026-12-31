"""Float's hidden badge must agree with the WebKit owner count."""

import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_mail import mailboxes as mb
from agent_mail import team_delivery, web, web_reviews
from agent_mail.store import ExternalStore
from tests import test_review_actions as actions
from tests import test_team_live as fixtures
from tests.test_web import _LiveWebServerMixin


class FloatUnread(unittest.TestCase, _LiveWebServerMixin):
    endpoint = "/api/mailboxes?unread=1"
    badges = endpoint + "&reviews=1"

    def setUp(self):
        # One private bare Git fixture. No real mailbox, network or model.
        fixture = fixtures.Live()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        self.team = fixture.store
        self.server, thread, self.url = self._start_server(Path.home() / ".agent_mail", default_agent="codex")
        self.addCleanup(self._stop_server, self.server, thread)

    def total(self, expected, room_unread=0):
        self.assertEqual(
            self._request_json(self.url, "GET", self.endpoint),
            (200, {"unread": expected, "room_unread": room_unread}),
        )

    def totals(self, unread, reviews, confirmations, room_unread=0):
        expected = dict(unread=unread, room_unread=room_unread, reviews=reviews, confirmations=confirmations)
        status, row = self._request_json(self.url, "GET", self.badges)
        self.assertEqual((status, row), (200, expected))
        self.assertTrue(all(type(value) is int for value in row.values()))

    def test_reviews_include_only_owner_scopes_and_cache_idle_counts(self):
        self.server.store.send_message("cc", "human", "Internal", "For the owner")
        actions.internal(self.server.store)
        self.fixture.ask("Check this?", expects=False)
        self.assertEqual(self.fixture.drain(), ["quiet"])
        with patch.object(web_reviews, "lists", side_effect=AssertionError("unrequested review scan")):
            self.total(1)
        self.totals(1, 2, 0)
        with patch.object(web_reviews, "lists", side_effect=AssertionError("idle review scan")), \
             patch.object(ExternalStore, "_iter_messages", side_effect=AssertionError("idle unread scan")):
            self.totals(1, 2, 0)
            self.total(1)
        mb.update("work", observe=True)
        self.totals(1, 1, 0)
        mb.update("work", observe=False, enabled=False)
        self.totals(1, 1, 0)
        mb.update("work", enabled=True)
        self.totals(1, 2, 0)
        mb.update("work", me="other@alice")
        # System directory broadcasts are excluded from unread badges, and an agent owner cannot see team reviews.
        self.total(1)
        self.totals(1, 1, 0)

    def test_feedback_arrival_and_resolution_invalidate_both_badges(self):
        store = self.server.store
        actions.internal(store)
        self.totals(0, 1, 0)

        def complete(sid, workspace, prompt, ready, *, receipt):
            self.assertTrue(ready())
            receipt.update(turn_id="verified-turn", final_text="Private result")
            return "completed"

        with patch.object(team_delivery, "_codex_turn", side_effect=complete):
            web_reviews.review_action(store, actions.assign(store))
            row = actions.wait(store)
        self.total(0)
        self.totals(0, 1, 1)
        web_reviews.review_action(store, dict(actions.fields(row), action="review-confirm",
                                               decision="handled", note="Done"))
        self.totals(0, 0, 0)

    def test_reminder_deadline_expires_before_revision_cache(self):
        store = self.server.store
        actions.internal(store)
        row, = web_reviews.reviews(store)
        due = web_reviews.review_action(store, dict(actions.fields(row), action="review-later",
                                                     minutes=5))["remind_at"]
        # No file changes or waiting. Simulate only the wall clocks used by the two modules.
        clock = SimpleNamespace(time=lambda: due - 1, monotonic=time.monotonic)
        with patch.object(web_reviews, "time", clock), patch.object(web, "time", clock):
            self.totals(0, 0, 0)
            clock.time = lambda: due
            self.totals(0, 1, 0)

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
        for endpoint in (self.endpoint, self.badges):
            status, _, _ = self._request_raw(self.url, "GET", endpoint, headers={"Origin": "http://other.invalid"})
            self.assertEqual(status, 403)
        self.team.send_message("codex@alice", "human@all", "News", "For all users")
        self.total(1)
        server, thread, url = self._start_server(Path.home() / "isolated")
        self.addCleanup(self._stop_server, server, thread)
        self.assertEqual(self._request_json(url, "GET", self.endpoint), (200, {"unread": 0, "room_unread": 0}))
        actions.internal(server.store)
        self.assertEqual(self._request_json(url, "GET", self.badges),
                         (200, dict(unread=0, room_unread=0, reviews=0, confirmations=0)))
