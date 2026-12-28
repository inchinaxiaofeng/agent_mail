"""Owner feedback after an explicit handoff, with the Desktop boundary stubbed."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_mail import mailbox_api, review_sessions, team_delivery, web_reviews
from agent_mail.store import MailStore, ValidationError
from tests.test_review_actions import assign, fields, internal, reply, wait


class Feedback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, HOME=str(Path(tmp.name).resolve()), AGENT_MAIL_HOME="")
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore()
        _, self.mid = internal(self.store)
        self.server = SimpleNamespace(store=self.store)

    def post(self, body):
        return mailbox_api.request(self.server, body, "POST")

    def preview(self, row):
        return self.post(dict(fields(row), action="review-preview"))

    def dispatch(self, text, turn="verified-turn", raises=False):
        def complete(sid, workspace, prompt, ready, *, receipt):
            self.assertNotIn("Please check?", prompt)
            self.assertIn("【回信草稿】", prompt)
            self.assertTrue(ready())
            receipt.update(turn_id=turn, final_text=text)
            if raises:
                raise RuntimeError("incomplete")
            return "completed"

        with patch.object(team_delivery, "_codex_turn", side_effect=complete):
            self.post(assign(self.store))
            return wait(self.store)

    def test_feedback_is_private_and_survives_confirmation(self):
        original = self.store.read_message(self.mid, agent_id="codex")
        row = self.dispatch("【核对结果】\r\nOwner only.\r\n【回信草稿】\r\nDraft.\n")
        self.assertTrue(row["has_result"])
        self.assertEqual(row["state"], "assigned")
        listing = json.dumps(mailbox_api.request(self.server, {}, "GET"))
        self.assertNotIn("Owner only.", listing)
        self.assertNotIn("Draft.", listing)
        with self.assertRaises(ValidationError):
            self.post(dict(fields(row), action="review-preview", identity="codex"))
        detail = self.preview(row)
        self.assertEqual(detail["feedback"], dict(
            summary="Owner only.", draft="Draft.", session="worker",
            turn_id="verified-turn", truncated=False,
        ))
        for key in ("final_text", "feedback", "grant"):
            self.assertNotIn(key, detail["events"][-1])
        self.assertEqual(self.store.read_message(self.mid, agent_id="codex"), original)
        self.post(dict(fields(row), action="review-confirm", decision="handled", note="Verified"))
        self.assertEqual(web_reviews.reviews(self.store), [])
        (history,) = web_reviews.lists(self.store)[1]
        self.assertFalse(history["has_result"])
        self.assertEqual(self.preview(history)["feedback"], detail["feedback"])
        # Confirming removes the local follow-up without changing the shared letter.
        self.assertTrue(original["needs_reply"])
        self.assertEqual(
            self.store.read_message(self.mid, agent_id="codex"),
            dict(original, needs_reply=False),
        )
        self.assertEqual(len(list(self.store._iter_messages())), 1)
        if os.name != "nt":
            (journal,) = (self.store.tmp_dir / "review-decisions").glob("*.json")
            self.assertEqual(journal.stat().st_mode & 0o077, 0)

    def test_return_then_empty_turn_does_not_reuse_a_result(self):
        row = self.dispatch("First summary")
        self.post(dict(fields(row), action="review-confirm", decision="open", note="Check again"))
        current, = web_reviews.reviews(self.store)
        self.assertIsNone(self.preview(current)["feedback"])
        self.assertFalse(current["has_result"])
        with self.assertRaises(ValidationError):
            self.post(reply(row))
        second = self.dispatch("  ", turn="next-turn")
        self.assertFalse(second["has_result"])
        self.assertIsNone(self.preview(second)["feedback"])
        self.assertEqual(second["state"], "assigned")

    def test_unconfirmed_text_never_escapes(self):
        row = self.dispatch("Unconfirmed", raises=True)
        self.assertEqual(row["state"], "uncertain")
        self.assertFalse(row["has_result"])
        self.assertIsNone(self.preview(row)["feedback"])
        for path in (self.store.tmp_dir / "review-decisions").glob("*.json"):
            self.assertNotIn("Unconfirmed", path.read_text())

    def test_draft_remains_separate_from_sent_mail(self):
        row = self.dispatch("【核对结果】\nPrivate note\n【回信草稿】\nProposed.")
        self.assertEqual(self.preview(row)["feedback"]["draft"], "Proposed.")
        with self.assertRaises(ValidationError):
            self.post(dict(reply(row), confirm=False))
        self.assertEqual(len(list(self.store._iter_messages())), 1)
        self.post(reply(row))
        messages = [m for m in self.store._iter_messages() if m.reply_to == self.mid]
        self.assertEqual([m.body.strip() for m in messages], ["Human reviewed this."])
        pending, = web_reviews.reviews(self.store)
        self.assertTrue(pending["has_result"])
        self.assertEqual(pending["reply"], messages[0].id)
        self.assertEqual(self.preview(pending)["feedback"]["summary"], "Private note")
        self.assertFalse(web_reviews.lists(self.store)[1])
        with self.assertRaises(ValidationError):
            self.post(reply(pending))
        self.post(dict(fields(pending), action="review-confirm", decision="handled", note="Verified"))
        self.assertFalse(web_reviews.reviews(self.store))
        history, = web_reviews.lists(self.store)[1]
        self.assertTrue(history["confirmed"])
        self.assertFalse(history["has_result"])
        self.assertEqual(self.preview(history)["feedback"]["summary"], "Private note")

    def test_ambiguous_or_oversized_output_never_prefills_a_draft(self):
        parse = review_sessions._feedback
        for text in (None, " \n", "【核对结果】", b"Not text"):
            self.assertIsNone(parse(text))
        for text in ("Summary", "【回信草稿】\nUnknown", "【核对结果】\nOK\n【回信草稿】\nx\n【回信草稿】\ny"):
            self.assertEqual(parse(text)["draft"], "")
        for text in ("X" * 8001, "【核对结果】\nOK\n【回信草稿】\n" + "X" * 32001):
            item = parse(text)
            self.assertTrue(item["truncated"])
            self.assertLessEqual(len(item["summary"]), 8000)
            self.assertEqual(item["draft"], "")
