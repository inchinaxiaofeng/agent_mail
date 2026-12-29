"""Real signed local Git store. Stub only the original Desktop transport."""
import json
import re
import unittest
from unittest.mock import patch

from agent_mail import team_delivery as td, review_followup as f, web_reviews as w
from agent_mail.store import ValidationError
from tests import test_review_handoff as handoff
from tests.test_review_actions import fields, reply, wait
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
                         confirm=True, anchor=q["anchor"], grant=q["grant"],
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
        self.assertFalse(self.turns)
        bad = self.live.ask("waiting / router，已回信", kind="status", expects=False, parent=self.q)
        self.assertEqual(self.step()["evidence"], [bad])
        self.assertEqual(self.step()["phase"], "watch")
        self.assertEqual(self.step()["seen"], [bad])
        good = self.live.ask(self.evidence, kind="status", expects=False, parent=self.q)
        self.assertEqual(set(self.step()["evidence"]), {good,bad})
        self.assertEqual(self.step()["phase"], "done")
        self.assertEqual(self.entry()[0]["state"], "followed")
        self.assertEqual(self.step()["phase"], "done")
        self.assertEqual(len(self.turns), 2)

    def finish(self, **kwargs):
        self.live.web(**self.order(**kwargs))
        task = self.step()
        if task["phase"] == "send":
            task = self.step()
        self.live.ask(self.evidence, kind="status", expects=False, parent=task["question"])
        self.assertTrue(self.step()["evidence"])
        self.assertEqual(self.step()["phase"], "done")
        return self.entry()[0]

    def test_verdict_needs_owner_even_after_reply_and_restart(self):
        self.live.web(**dict(reply(self.entry()[0]), body="已收到"))
        row = self.finish()
        active, history = w.lists(self.store)
        self.assertIn(row, active)
        self.assertNotIn(row, history)
        self.assertTrue(row["has_result"])
        self.assertFalse(row["confirmed"])
        self.assertNotIn(self.mid, w.resolved_ids(self.store, ME, [self.entry()[1]]))
        before = self.entry()[2].read_bytes()
        self.assertEqual(self.step()["phase"], "done")
        self.assertEqual(before, self.entry()[2].read_bytes())
        preview = self.live.web(action="review-preview", **fields(row))
        self.assertEqual(preview["follow"]["question_subject"], "Topic")
        self.assertFalse(preview["follow"]["linked"])
        self.assertNotIn("grant", preview["follow"]["plan"])
        for action in ("review-done", "review-ignore", "review-later", "review-stop-follow"):
            with self.assertRaises(ValidationError):
                self.live.web(action=action, note="不应隐藏结果", minutes=5, confirm=True, **fields(row))
        accept = dict(fields(row), action="review-confirm", decision="handled", note="已核对回复")
        self.live.web(**accept)
        with self.assertRaises(ValidationError):
            self.live.web(**accept)
        done = self.entry()[0]
        self.assertTrue(done["confirmed"])
        self.assertFalse(done["has_result"])
        self.assertIn(done, w.lists(self.store)[1])
        self.assertIn(self.mid, w.resolved_ids(self.store, ME, [self.entry()[1]]))
        self.assertEqual(self.live.web(action="review-preview", **fields(done))["follow"], preview["follow"])
        self.assertEqual(len(self.turns), 1)

    def test_rework_uses_same_evidence_not_the_send_grant(self):
        row = self.finish(mode="send", subject="首次问题", body="本人仅批准一次")
        original = self.entry()[3][-1]["task"]
        retry = dict(fields(row), action="review-confirm", decision="open", note="复核每页的用时")
        for extras in ({}, {"rework": 1}, {"rework": True, "body": "不发送"},
                       {"rework": True, "session": "other"}, {"rework": True, "note": ""}):
            with self.assertRaises(ValidationError):
                self.live.web(**dict(retry, **extras))
        self.live.web(**retry, rework=True)
        self.assertEqual(self.entry()[0]["state"], "following")
        self.assertFalse(self.entry()[0]["has_result"])
        with self.assertRaises(ValidationError):
            self.live.web(**retry, rework=True)
        with patch.object(f, "_send", side_effect=AssertionError) as send:
            task = self.step()
            self.assertEqual(task["phase"], "done")
            self.assertEqual(task["plan"]["mode"], "track")
            self.assertNotIn("body", task["plan"])
            self.assertNotEqual(original["key"], task["key"])
            self.assertEqual(original["question"], task["question"])
            self.assertIn("复核每页的用时", self.turns[-1])
            self.assertEqual(self.step()["phase"], "done")
            send.assert_not_called()
        self.assertTrue(self.entry()[0]["has_result"])
        self.assertEqual(len(self.turns), 3)
        self.assertEqual(len([m for m in self.store._iter_messages() if m.subject == "首次问题"]), 1)

    def test_followup_and_router_feedback_can_be_checked_separately(self):
        from .test_review_router import Route

        owner = self.fake
        self.live.web(**reply(self.entry()[0]))
        with patch.object(td, "_codex_turn") as router:
            self.plan = '{"tasks":[{"project":1,"session":"new"},{"project":2,"session":"new"}],"reason":"both"}'
            self.prompts = []
            router.side_effect = lambda *a, **kw: Route.dispatch(self, *a, **kw)
            from agent_mail import review_projects as projects
            choices = [dict(id=k, label=k, path="/" + k) for k in ("Island", "Mail")]
            self.enterContext(patch.object(projects, "projects", return_value=choices))
            self.enterContext(patch.object(projects, "run",
                               side_effect=lambda *a, **kw: Route.project(self, *a, **kw)))
            self.live.web(action="review-route", instruction="查两个项目", confirm=True,
                          session="hub", work=False, **fields(self.entry()[0]))
            first = wait(self.store)
        self.assertTrue(first["has_result"])
        self.live.web(**self.order())
        self.live.web(action="review-stop-follow", confirm=True, **fields(self.entry()[0]))
        self.assertTrue(self.entry()[0]["has_result"])
        row = self.finish()
        self.assertTrue(row["has_result"])
        detail = self.live.web(action="review-preview", **fields(row))
        self.assertFalse(detail["follow"]["linked"])
        self.assertEqual(len(detail["feedback"]["projects"]), 2)
        self.assertEqual(detail["router"]["session"], "hub")
        self.assertNotIn("已核实", detail["router"]["context"])
        with patch.object(td, "_codex_turn", side_effect=lambda *a, **kw: Route.dispatch(self, *a, **kw)):
            self.live.web(action="review-route", instruction="补查回归条件", confirm=True,
                          session="hub", work=False, **fields(row))
            latest = wait(self.store)
        self.assertTrue(latest["has_result"])
        self.assertEqual(latest["state"], "assigned")
        self.assertEqual(owner.call_count, 1)
        self.assertEqual(len(self.prompts), 6)
        self.assertIn("补查回归条件", self.prompts[-1])
        self.assertEqual(latest["reply"], first["reply"])

    def test_rework_denied_if_original_owner_revoked(self):
        row = self.finish()
        self.core.unregister("answers")
        with self.assertRaises(ValidationError):
            self.live.web(action="review-confirm", decision="open", note="请再核实", rework=True, **fields(row))
        self.assertTrue(self.entry()[0]["has_result"])
        self.assertEqual(len(self.turns), 1)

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
        self.live.ask(self.evidence, kind="status", expects=False, parent=self.q)
        self.assertEqual(self.step()["phase"], "take")
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.assertEqual(self.step()["phase"], "take")
        self.assertEqual(len(list(f._due({}))),0)
        self.live.web(action="review-stop-follow",confirm=True,**fields(self.entry()[0]))
        self.assertEqual(self.step()["phase"], "stop")
        self.assertFalse(self.turns)

    def test_receipt_loss(self):
        self.live.web(**self.order(mode="send", subject="新问题", body="仅一次"))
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

    def test_legacy_condition_preserved_without_keyword_matching(self):
        self.live.web(**self.order(cold=True))
        self.assertIn(f.COLD, self.entry()[3][-1]["task"]["plan"]["criteria"])
        self.evidence = "Idle desktop woke automatically once without manual action or duplicates."
        self.live.ask(self.evidence, kind="status", expects=False, parent=self.q)
        self.assertEqual(self.step()["phase"], "take")
        self.assertEqual(self.step()["phase"], "done")
        self.assertEqual(len(self.turns), 1)
        self.assertIn(f.COLD, self.turns[0])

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
        self.assertFalse(list(f._due({})))
        self.assertFalse(self.turns)

    def test_closed_loop_reject_replies_on_same_thread_and_checks_guards(self):
        row = self.entry()[0]
        preview = self.live.web(action="review-preview", **fields(row))
        self.assertEqual(preview["rejection"], w.REJECTION)
        bad_body = dict(reply(row), resolution="reject", body="随意改写")
        with self.assertRaises(ValidationError):
            self.live.web(**bad_body)
        unconfirmed = dict(reply(row), resolution="reject", body=w.REJECTION, confirm=False)
        with self.assertRaises(ValidationError):
            self.live.web(**unconfirmed)
        wrong_sender = dict(reply(row), resolution="reject", body=w.REJECTION, from_agent=PEER)
        with self.assertRaises(ValidationError):
            self.live.web(**wrong_sender)
        sent = self.live.web(**dict(reply(row), resolution="reject", body=w.REJECTION))
        self.assertEqual(sent["state"], "handled")
        self.assertEqual(sent["receipt"], "verified")
        replies = [m for m in self.store._iter_messages() if m.reply_to == self.mid]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].from_agent, ME)
        self.assertEqual(replies[0].to, [PEER])
        self.assertEqual(replies[0].thread_id, self.entry()[1].thread_id)
        self.assertEqual(replies[0].body.strip(), w.REJECTION)
        self.assertFalse(w.reviews(self.store))
