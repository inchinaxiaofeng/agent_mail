"""Real signed local Git store. Stub only the original Desktop transport."""
import json
import re
import unittest
from unittest.mock import patch

from agent_mail import team_delivery as td, review_followup as f, web_reviews as w
from agent_mail.store import ValidationError
from tests import test_review_handoff as handoff
from tests.test_review_actions import fields, reply
from tests.test_team_live import ME, PEER


class Follow(unittest.TestCase):
    def setUp(self):
        handoff.TeamHandoff.setUp(self)
        self.q = self.live.ask("原联测问题", author=ME, to=PEER)
        f._bind(self.store, dict(identity=ME, session="answers", peer=PEER), self.q)
        self.turns = []
        self.evidence = "答案80秒。原总台空闲，自动唤醒，有提醒，未手动同步或补投，无重复。"
        self.fake = self.enterContext(patch.object(td, "_codex_turn", side_effect=self.dispatch))

    def dispatch(self, sid, root, prompt, reserve, *, receipt):
        self.assertEqual(sid, "answers")
        self.assertTrue(reserve())
        self.turns.append(prompt)
        accept = re.search(r'{"accepted": "[a-f0-9]+"}', prompt)
        receipt.update(turn_id="tid", final_text=accept[0] if accept else json.dumps(
            {"pass":True, "summary":"已核实", "quotes":[self.evidence]}))
        return "completed"

    def entry(self):
        return next(x for x in w._entries(self.store) if x[0]["id"] == self.mid)

    def order(self, **kwargs):
        i = self.entry()[0]
        data = self.live.web(action="review-preview", **fields(i))
        q = data["owners"][0]
        return dict(dict(fields(i), action="review-follow", mode="track", criteria="需要正确答案",
                         cold=True, confirm=True, anchor=q["anchor"], grant=q["grant"],
                         session=q["session"]), **kwargs)

    def step(self):
        f.advance(self.store, self.entry()[2], now=float("inf"))
        return self.entry()[3][-1]["task"]

    def test_reply_approval_restart_and_evidence(self):
        r = self.live.web(**dict(reply(self.entry()[0]), body="OK"))
        self.assertFalse(w.reviews(self.store))
        request = self.order()
        self.live.web(**request)
        with self.assertRaises(ValidationError):
            self.live.web(**request)
        self.assertEqual(self.step()["phase"], "watch")
        self.assertEqual(self.step()["verified"], True)
        self.assertEqual(self.entry()[0]["reply"], r["reply"])
        self.assertEqual(self.entry()[0]["state"], "following")
        self.live.ask("OK", kind="status", expects=False, parent=self.q)
        self.live.ask(self.evidence, kind="status", expects=False)
        self.assertEqual(self.step()["phase"], "watch")
        self.assertEqual(len(self.turns), 1)
        bad = self.live.ask("waiting / router，已回信", kind="status", expects=False, parent=self.q)
        self.assertEqual(self.step()["evidence"], [bad])
        self.assertEqual(self.step()["phase"], "watch")
        self.assertEqual(self.step()["seen"], [bad])
        good = self.live.ask(self.evidence, kind="status", expects=False, parent=self.q)
        self.assertEqual(set(self.step()["evidence"]), {good,bad})
        self.assertEqual(self.step()["phase"], "done")
        self.assertEqual(self.entry()[0]["state"], "followed")
        self.assertEqual(self.step()["phase"], "done")
        self.assertEqual(len(self.turns), 3)

    def test_approved_new_question_once(self):
        data = self.order(mode="send",subject="唯一测试标题",body="只发这一封")
        self.live.web(**data)
        self.assertEqual(self.step()["phase"], "send")
        mid = self.step()["question"]
        self.assertNotEqual(mid, self.q)
        for _ in range(3):
            self.assertTrue(self.step()["verified"])
        self.assertEqual([m.id for m in self.store._iter_messages() if m.subject == data["subject"]],[mid])
        self.assertEqual(len(self.turns),1)

    def test_busy_and_cancel(self):
        self.live.web(**self.order())
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.assertEqual(self.step()["phase"], "take")
        self.assertEqual(len(list(f._due({}))),0)
        self.live.web(action="review-stop-follow",confirm=True,**fields(self.entry()[0]))
        self.assertEqual(self.step()["phase"], "stop")
        self.assertFalse(self.turns)

    def test_receipt_loss(self):
        self.live.web(**self.order())
        def timeout(sid, root, prompt, reserve, *, receipt):
            reserve()
            raise TimeoutError
        with patch.object(td, "_codex_turn",side_effect=timeout):
            task = self.step()
        self.assertEqual(task["phase"], "turn")
        with patch.object(f, "_recover_turn", return_value=dict(turn_id="ret",
                          final_text=json.dumps({"accepted":task["key"][:16]}))):
            self.assertEqual(self.step()["accepted"],"ret")
        self.assertFalse(self.turns)

    def test_revocation(self):
        data = self.order()
        for changes in [dict(confirm=False), dict(session="designer"), dict(grant="x"),
                        dict(identity=ME),dict(mode="track",subject="New")]:
            with self.assertRaises(ValidationError):
                self.live.web(**dict(data,**changes))
        self.live.web(**data)
        self.core.unregister("answers")
        self.step()
        self.assertFalse(self.turns)

    def test_negative_cold_evidence_even_if_model_says_pass(self):
        from types import SimpleNamespace
        for text in ["总台空闲，没自动唤醒，未手动同步，无重复",
                     "原总台空闲，自动唤醒，未手动同步，无重复提醒，但重复投递两次",
                     "空闲但未自动唤醒，未手动，无重复", "非空闲，自动出现，未手动，无重复",
                     "空闲，自动唤醒失败，未手动，无重复", "空闲，自动唤醒，手动同步，有重复"]:
            result = json.dumps({"pass":True,"quotes":[text],"summary":"已验证"})
            task = dict(evidence=["a"],plan={"cold":True})
            self.assertFalse(f._verdict(result, task, [SimpleNamespace(id="a",body=text)])[0])

    def test_lost_outbox_receipt_recover_only_same_question(self):
        self.live.web(**self.order(mode="send",subject="掉线测试",body="一次"))
        self.step()
        with patch.object(f.publish, "finish",side_effect=TimeoutError):
            task = self.step()
        self.assertEqual(task["phase"],"watch")
        for _ in range(2):
            self.assertEqual(self.step()["question"], task["question"])
        self.assertEqual(len(list(f._duplicates(self.store, task["plan"]))), 1)

    def test_scheduler_reload(self):
        self.live.web(**self.order())
        path = self.entry()[2]
        self.assertEqual([p for _,p in f._due({})],[path])
        f.advance(self.store,path)
        self.assertEqual([p for _,p in f._due({})],[path])
        f.advance(self.store,path)
        self.assertFalse(list(f._due({})))
        self.assertEqual(len(self.turns),1)
