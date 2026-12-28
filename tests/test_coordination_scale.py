"""Offline replay. Distinct agy session scopes share one local cache, no models or accounts."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_mail import discovery as d
from agent_mail import subscriptions
from tests import test_coordination as fixture
from tests.test_hub import REPO


class Replay(unittest.TestCase):
    def setUp(self):
        fixture.Board.setUp(self)

    def replay(self, count, selected):
        sessions = [f"desk-{n}" for n in range(count)]

        def turn(sid, event="PreInvocation"):
            response = d.hook(
                "agy", {"hookEventName": event, "conversationId": sid, "invocationNum": 0}
            )
            return response["injectSteps"][0]["systemMessage"]["systemMessage"] if response else ""

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, HOME=folder, USERPROFILE=folder),
        ):
            self.rows[:] = [fixture.note(1, "original")]
            for sid in sessions[:selected]:
                subscriptions.change(
                    d.database, REPO, "agy", d.scope("agy", session=sid), 3, "bob", "path", True
                )
                self.assertFalse(turn(sid, "SessionStart"))
            self.client.reset_mock()
            now = time.time()
            self.rows.extend(fixture.note(i, "ignore", key="noise" + str(i)) for i in range(2, 16))
            for step in range(1, 6):
                rev = step + 15
                self.rows.append(
                    fixture.note(rev, "answer-" + str(step), base=rev - 1 if step > 1 else 1)
                )
                with patch.object(time, "time", return_value=now + step * 200):
                    d.background()
                    d.background()
            # A quiet tick reads just the index of the same thread.
            with patch.object(time, "time", return_value=now + 1200):
                d.background()
            requests = self.client.call_count
            bodies = sum("url body" in call.args[2]["query"] for call in self.client.call_args_list)
            self.assertEqual((requests, bodies), (11, 5))
            stopped = sum(bool(turn(sid, "Stop")) for sid in sessions)
            first = [turn(sid) for sid in sessions]
            duplicate = sum(bool(turn(sid)) for sid in sessions)
            missed = sum(card.count("answer-5") != 1 for card in first[:selected])
            unexpected = sum(bool(card) for card in first[selected:])
            self.assertEqual((stopped, duplicate, missed, unexpected), (0, 0, 0, 0))
            self.assertTrue(
                all(
                    "ignore" not in card and card.count("answer-") == 1 for card in first[:selected]
                )
            )
            self.assertEqual(self.client.call_count, requests)
            self.assertFalse(self.writes)
            return {
                "scopes": count,
                "subscribed": selected,
                "displayed": sum(map(bool, first)),
                "missed": missed,
                "duplicate": duplicate,
                "unexpected": unexpected,
                "stop": stopped,
                "sync_reads": requests,
                "full_reads": bodies,
                "setup_reads": selected,
            }

    def test_scale(self):
        for count, selected in [(1, 1), (5, 5), (20, 20), (100, 100), (100, 5)]:
            with self.subTest(scopes=count, selected=selected):
                result = self.replay(count, selected)
                if __name__ == "__main__":
                    print(json.dumps(result))


if __name__ == "__main__":
    unittest.main()
