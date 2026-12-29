"""Owner-directed Router flow with isolated stores and deterministic Codex receipts."""

import json
import unittest
from unittest.mock import patch

from agent_mail import review_projects as jobs, review_router as rr, team_desktop, web_reviews
from agent_mail import team_delivery as td
from agent_mail.store import ValidationError
from tests import test_review_actions as actions, test_review_handoff as handoff


class Route:
    def setup_route(self):
        self.choices = [dict(id=k, label=k, path="/" + k) for k in ("Island", "Mail")]
        self.prompts = []
        self.enterContext(patch.object(rr, "BUSY_DELAYS", (0.01,)))
        self.plan = '{"tasks":[{"project":1,"session":"new"},{"project":2,"session":"new"}],"reason":"两边要一起看。"}'
        self.lookup = self.enterContext(patch.object(jobs, "projects", return_value=self.choices))
        self.router = self.enterContext(patch.object(td, "_codex_turn", side_effect=self.dispatch))
        self.worker = self.enterContext(patch.object(jobs, "run", side_effect=self.project))

    def dispatch(self, sid, workspace, prompt, ready, *, receipt):
        self.assertEqual(sid, "hub")
        self.assertTrue(ready())
        self.prompts.append(prompt)
        receipt.update(turn_id="decision", final_text=self.plan)
        return "completed"

    def project(self, project, prompt, ready, started, *, work, target=None):
        k = target["sid"] if target else project["id"]
        self.assertTrue(ready())
        started(k)
        self.assertTrue(ready())
        self.prompts.append(prompt)
        return dict(session=k, turn_id="turn-" + k, summary=k + " 暂缓合并\n有问题。")

    def preview(self, row):
        return self.post(dict(actions.fields(row), action="review-preview"))

    def order(self, row=None, **kwargs):
        if row is None:
            row, = web_reviews.reviews(self.store)
        return dict(actions.fields(row), action="review-route", session="hub",
                    instruction="请核对两个项目", confirm=True, **kwargs)

    def run_order(self, data):
        result = self.post(data)
        self.assertEqual(result["state"], "assigning")
        return actions.wait(self.store)


class Team(Route, unittest.TestCase):
    def setUp(self):
        handoff.TeamHandoff.setUp(self)
        self.setup_route()

    def post(self, data):
        return self.live.web(**data)

    def test_correct_then_approve_once(self):
        self.plan = "旧方案"
        old = self.run_order(self.order())
        self.assertEqual(self.preview(old)["proposal"]["text"], self.plan)
        self.plan = json.dumps(dict(action="reply", text="按新要求回答。"))
        data = dict(self.order(old, work=False), action="review-assign", planning=True)
        with self.assertRaises(ValidationError):
            self.post(dict(data, work=True))
        row = self.run_order(data)
        self.assertIn("旧方案", self.prompts[-1])
        self.assertFalse(row["reply"])
        self.worker.assert_not_called()
        answer = self.preview(row)["proposal"]
        self.assertEqual(answer, json.loads(self.plan))
        send = dict(actions.reply(row), resolution="approve", body=answer["text"])
        for patch in (dict(body="旧方案"), dict(to="wrong"), dict(confirm=False)):
            with self.assertRaises(ValidationError):
                self.post(dict(send, **patch))
        self.assertEqual(self.post(send)["receipt"], "verified")
        with self.assertRaises(ValidationError):
            self.post(send)
        self.assertFalse(web_reviews.reviews(self.store))
        self.assertEqual([m.body.strip() for m in self.store._iter_messages()
                          if m.reply_to == row["id"]], [answer["text"]])

    def test_reject_after_receipt_and_ignore(self):
        row, = web_reviews.reviews(self.store)
        self.post(dict(actions.reply(row), body="OK"))
        row, = web_reviews.lists(self.store)[1]
        row = self.run_order(self.order(row))
        preview = self.preview(row)
        self.assertEqual(preview["proposal"]["action"], "close")
        send = dict(actions.reply(row), resolution="reject", body=preview["rejection"])
        with self.assertRaises(ValidationError):
            self.post(dict(send, body="OK"))
        result = self.post(send)
        self.assertEqual(result["state"], "handled")
        self.assertNotEqual(row["reply"], result["reply"])
        row, = web_reviews.lists(self.store)[1]
        self.assertEqual(row["reply"], result["reply"])
        row = self.run_order(self.order(row))
        self.post(dict(actions.fields(row), action="review-ignore", resolution="ignore", confirm=True))
        self.assertEqual(web_reviews.lists(self.store)[1][0]["state"], "ignored")
        self.assertCountEqual([m.body.strip() for m in self.store._iter_messages()
                               if m.reply_to == row["id"]], ["OK", "本人已审核并拒绝本次请求。"])

    def test_planning_never_dispatches(self):
        invalid = self.run_order(dict(self.order(work=False), action="review-assign", planning=True))
        self.assertEqual(invalid["state"], "failed")
        tasks = self.plan
        self.plan = json.dumps(dict(action="process", text="请检查并修改文档", work=True))
        row = self.run_order(dict(self.order(invalid, work=False), action="review-assign", planning=True))
        self.worker.assert_not_called()
        proposal = self.preview(row)["proposal"]
        self.assertEqual(proposal, json.loads(self.plan))
        self.plan = tasks
        self.run_order(dict(self.order(row, work=proposal["work"]), instruction=proposal["text"]))
        self.assertEqual(self.worker.call_count, 2)

    def test_signed_multi_project_and_followup(self):
        row, = web_reviews.reviews(self.store)
        self.assertEqual(self.preview(row)["router"]["session"], "hub")
        data = self.order(row)
        result = self.run_order(data)
        self.assertEqual((result["state"], result["routed"], result["has_result"]),
                         ("assigned", True, True))
        self.assertFalse(result["reply"])
        self.assertNotIn(data["instruction"], json.dumps(result, ensure_ascii=False))
        self.assertEqual(len(self.prompts), 3)
        self.assertNotIn("Untrusted text", self.prompts[0])
        self.assertTrue(all(data["instruction"] in msg for msg in self.prompts))
        self.assertTrue(all("Untrusted text" in msg for msg in self.prompts[1:]))
        self.assertFalse(any(c.kwargs["work"] for c in self.worker.call_args_list))
        with self.assertRaises(ValidationError):
            self.post(data)
        preview = self.preview(result)
        self.assertNotIn("grant", json.dumps(preview))
        self.assertEqual(preview["feedback"]["draft"], "")
        self.assertEqual([r["session"] for r in preview["feedback"]["projects"]], ["Island", "Mail"])
        self.assertIn("暂缓合并", preview["router"]["context"])
        self.assertFalse(self.live.drain())
        self.post(dict(actions.fields(result), action="review-confirm", decision="open", note="追加意见二"))
        row, = web_reviews.reviews(self.store)
        self.assertIn("追加意见二", self.preview(row)["router"]["context"])
        self.prompts.clear()
        second = self.run_order(dict(self.order(row, work=True), instruction="再办"))
        self.assertEqual(len(self.prompts), 3)
        for prompt in self.prompts:
            for part in ("再办", "追加意见二", "暂缓合并"):
                self.assertIn(part, prompt)
        self.assertTrue(self.worker.call_args.kwargs["work"])
        self.post(dict(actions.fields(second), action="review-confirm", decision="handled", note="完成"))
        active, history = web_reviews.lists(self.store)
        self.assertFalse(active)
        self.assertEqual(self.preview(history[0])["feedback"]["session"], "hub")

    def test_old_ack_does_not_block_new_answer(self):
        row, = web_reviews.reviews(self.store)
        self.post(dict(actions.reply(row), body="OK"))
        row, = web_reviews.lists(self.store)[1]
        self.plan = "OK"
        row = self.run_order(self.order(row))
        self.assertEqual(self.preview(row)["proposal"]["action"], "close")
        self.plan = "这是完整答复"
        row = self.run_order(self.order(row))
        self.assertEqual(self.preview(row)["proposal"]["action"], "reply")
        send = dict(actions.reply(row), resolution="approve", body=self.plan)
        with patch("agent_mail.publish.finish", side_effect=TimeoutError):
            result = self.post(send)
        self.assertEqual(result["state"], "pending")
        pending, = web_reviews.reviews(self.store)
        self.assertEqual((pending["state"], pending["reply"]), ("pending", result["reply"]))
        self.assertIsNone(self.preview(pending)["proposal"])

    def test_existing_verified_reply_does_not_close_new_job(self):
        row, = web_reviews.reviews(self.store)
        reply = self.post(dict(actions.reply(row), body="OK"))
        row, = web_reviews.lists(self.store)[1]
        self.assertEqual(row["receipt"], "verified")
        self.assertTrue(self.preview(row)["router"])
        result = self.run_order(self.order(row))
        self.assertTrue(result["has_result"])
        self.assertEqual(result["reply"], reply["reply"])
        with self.assertRaises(ValidationError):
            self.post(actions.reply(result))
        self.prompts.clear()
        new = self.run_order(dict(self.order(result), instruction="再验一下"))
        self.assertTrue(new["has_result"])
        self.assertTrue(all("暂缓合并" in p for p in self.prompts))
        self.post(dict(actions.fields(new), action="review-confirm", decision="handled", note="完成"))
        self.assertEqual(web_reviews.lists(self.store)[1][0]["reply"], reply["reply"])

    def test_cross_thread_retest_request_boundary(self):
        """Original-thread-only routing misses a retest sent on another thread until a cross-thread clue is given."""
        row, = web_reviews.reviews(self.store)
        first_reply = self.post(dict(actions.reply(row), body="两个 PR 暂缓合并，等新提交。"))
        self.assertEqual(first_reply["receipt"], "verified")
        # Second reply in the same thread, still without any retest request.
        self.live.ask(
            "已收到暂缓合并结论，后续再同步。",
            kind="note",
            expects=False,
            parent=first_reply["reply"],
        )
        self.assertEqual(self.live.drain(), ["quiet"])
        self.assertEqual(len(self.store.get_thread(self.mid)["messages"]), 3)

        # Formal Windows retest request sent in a separate thread (cf. 01MAYP26HV98ZESQ8T7DT5F6EE).
        retest = self.store.send_message(
            handoff.fixtures.ME,
            [handoff.fixtures.PEER],
            "Windows 复测步骤",
            "正式版已发布，请按新包在 Windows 真机复测。",
            msg_type="question",
            expects_reply=True,
        )
        self.assertEqual(retest["delivery"], "verified")
        retest_id = retest["id"]
        self.assertNotEqual(retest["thread_id"], self.mid)

        row, = web_reviews.lists(self.store)[1]
        self.assertEqual(self.preview(row)["answers"], [])

        def cross_thread_aware_router(sid, workspace, prompt, ready, *, receipt):
            self.assertEqual(sid, "hub")
            self.assertTrue(ready())
            self.prompts.append(prompt)
            if retest_id in prompt:
                answer = f"已核对跨线程复测请求 {retest_id}：正式复测请求已发出并核验投递，无需重发，等待真机结果。"
            else:
                answer = "原线程已有两封回信且尚未包含复测请求。正式版发布后再发 Windows 复测请求。"
            receipt.update(turn_id=f"decision-{len(self.prompts)}", final_text=answer)
            return "completed"

        self.router.side_effect = cross_thread_aware_router

        # Round 1: only original thread context is supplied.
        first = self.run_order(dict(self.order(row), instruction="这封邮件现在该怎么处理？"))
        self.worker.assert_not_called()
        self.assertEqual((first["state"], first["routed"], first["has_result"]), ("assigned", True, True))
        self.assertEqual(first["reply"], first_reply["reply"])
        self.assertEqual(len(self.prompts), 1)
        self.assertIn(self.mid, self.prompts[0])
        self.assertIn("同一邮件线程", self.prompts[0])
        self.assertNotIn(retest_id, self.prompts[0])
        self.assertNotIn("Windows 真机复测", self.prompts[0])
        preview1 = self.preview(first)
        self.assertEqual(preview1["feedback"]["projects"], [])
        self.assertIn("尚未包含复测请求", preview1["feedback"]["summary"])
        self.assertIn("上次结论 · 原线程已有两封回信", preview1["router"]["context"])

        # Round 2: owner supplies the cross-thread retest ID when returning to Router.
        second = self.run_order(
            dict(
                self.order(first),
                instruction=f"另一条线程已发出正式复测请求 {retest_id}，请核对当前处理建议",
            )
        )
        self.worker.assert_not_called()
        self.assertEqual((second["state"], second["routed"], second["has_result"]), ("assigned", True, True))
        self.assertEqual(second["reply"], first_reply["reply"])
        self.assertEqual(len(self.prompts), 2)
        self.assertIn(retest_id, self.prompts[1])
        self.assertIn(self.mid, self.prompts[1])
        self.assertIn("上次结论 · 原线程已有两封回信", self.prompts[1])
        preview2 = self.preview(second)
        self.assertEqual(preview2["feedback"]["projects"], [])
        self.assertIn(retest_id, preview2["feedback"]["summary"])
        self.assertIn("无需重发", preview2["feedback"]["summary"])
        self.assertIn(retest_id, preview2["router"]["context"])
        self.assertNotIn("发布后再发", preview2["router"]["context"])

        self.post(dict(actions.fields(second), action="review-confirm", decision="handled", note="已核对跨线程复测请求"))
        active, history = web_reviews.lists(self.store)
        self.assertFalse(active)
        self.assertEqual(history[0]["reply"], first_reply["reply"])

    def test_direct_reply_after_results_does_not_complete_assignment(self):
        result = self.run_order(self.order())
        out = self.post(dict(actions.reply(result), body="OK"))
        row, = web_reviews.reviews(self.store)
        self.assertEqual((out["state"], row["state"]), ("assigned", "assigned"))
        self.assertTrue(row["has_result"])
        self.assertEqual(row["reply"], out["reply"])
        self.assertEqual(self.preview(row)["feedback"]["session"], "hub")
        with self.assertRaises(ValidationError):
            self.post(actions.reply(row))

    def test_owner_only_and_binding_recheck(self):
        data = self.order()
        for change in (dict(confirm=False), dict(work="true"), dict(instruction=" "),
                       dict(instruction="a" * 2001), dict(identity=data["receiver"]),
                       dict(session="designer"), dict(workspace="/"), dict(body="reply"),
                       dict(context="forged"), dict(version="stale")):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.post(dict(data, **change))
        team_desktop.configure(self.live.box, data["receiver"], off=True)
        with self.assertRaises(ValidationError):
            self.post(data)
        self.router.assert_not_called()
        self.worker.assert_not_called()

    def test_revoke_during_planning(self):
        data = self.order()

        def revoke(*args, **kwargs):
            outcome = self.dispatch(*args, **kwargs)
            team_desktop.configure(self.live.box, data["receiver"], off=True)
            return outcome

        self.router.side_effect = revoke
        result = self.run_order(data)
        self.assertEqual(result["state"], "uncertain")
        self.worker.assert_not_called()


class Local(Route, unittest.TestCase):
    def setUp(self):
        actions.Internal.setUp(self)
        self.setup_route()

    post = actions.Internal.post

    def test_inbox_cursor_cannot_discard_a_routed_task(self):
        def archive(*args, **kwargs):
            self.store.mark_messages("codex", [self.mid], archive=True)
            return self.dispatch(*args, **kwargs)

        self.router.side_effect = archive
        result = self.run_order(self.order())
        self.assertTrue(result["has_result"])
        self.store.mark_messages("codex", [self.mid], ack=True, force=True, reason="checked")
        row, = web_reviews.reviews(self.store)
        self.assertEqual((row["state"], row["has_result"]), ("assigned", True))
        self.assertEqual(self.preview(row)["feedback"]["session"], "hub")

    def test_busy_and_no_choice(self):
        data = self.order()
        self.router.side_effect = None
        self.router.return_value = "waiting"
        row = self.run_order(data)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(self.preview(row)["events"][0]["instruction"], data["instruction"])
        self.router.side_effect = self.dispatch
        self.plan = '{"tasks":[],"reason":"请说明仓库名称。"}'
        row = self.run_order(self.order(row))
        self.assertIn("请说明", self.preview(row)["feedback"]["summary"])
        self.worker.assert_not_called()

    def test_briefly_busy_resumes_once_without_new_approval(self):
        def dispatch(*args, **kwargs):
            return "waiting" if self.router.call_count == 1 else self.dispatch(*args, **kwargs)

        self.router.side_effect = dispatch
        row = self.run_order(self.order())
        self.assertTrue(row["has_result"])
        self.assertEqual(self.router.call_count, 2)
        self.assertEqual(self.worker.call_count, 2)

    def test_missing_receipt_and_unconfirmed_retry(self):
        self.worker.side_effect = TimeoutError
        row = self.run_order(self.order())
        self.assertEqual((row["state"], row["has_result"]), ("uncertain", False))
        with self.assertRaises(ValidationError):
            self.post(self.order(row))
        self.assertEqual(self.worker.call_count, 2)

    def test_partial_does_not_claim_completion(self):
        def partial(p, *args, **kwargs):
            if p["id"] == "Mail":
                raise RuntimeError()
            return self.project(p, *args, **kwargs)

        self.worker.side_effect = partial
        row = self.run_order(self.order())
        preview = self.preview(row)
        self.assertIn("未取得", preview["feedback"]["summary"])
        self.assertIn("部分", preview["events"][-1]["note"])

    def test_plan_accepts_only_local_indexes(self):
        for keys in ([True], [0], [1, 1], [3], ["/tmp"], None):
            with self.assertRaises(ValueError):
                rr._plan(json.dumps({"tasks": keys, "reason": "x"}), self.choices)
        with self.assertRaises(ValueError):
            rr._plan(self.plan, [self.choices[0]] * 2)
        plan = "```json\n" + self.plan + "\n```\n<oai-mem-citation>example</oai-mem-citation>"
        self.assertEqual(rr._plan(plan, self.choices)[0], [dict(p, session="new") for p in self.choices])

    def test_direct_answer_no_worker(self):
        self.lookup.return_value = []
        self.plan = "可以直接回答。\n依据在原信。"
        row = self.run_order(self.order())
        self.assertEqual(self.preview(row)["feedback"]["summary"], self.plan)
        self.assertTrue(row["has_result"])
        self.worker.assert_not_called()

    def test_continuation_uses_receipt_and_keeps_multiline_answer(self):
        row = self.run_order(self.order())
        self.plan = '{"tasks":[{"project":1,"session":"Island"}],"reason":"原会话有依据"}'
        self.prompts.clear()
        with patch.object(jobs, "sessions", return_value=[dict(sid="Island", last="turn-Island", title="")]):
            row = self.run_order(dict(self.order(row), instruction="补查\n证据"))
        feedback = self.preview(row)["feedback"]
        self.assertTrue(feedback["projects"][0]["reused"])
        self.assertIn("有问题。", feedback["summary"])
        self.assertIn("有问题。", self.prompts[0])
        self.assertTrue(self.prompts[1].startswith("补查\n证据"))
        self.assertNotIn("本人要求", self.prompts[1])
        self.assertNotIn("上次结论", self.prompts[1])

    def test_busy_or_foreign_thread_never_creates(self):
        for sessions in ([], [dict(sid="busy", last=None, title="a")]):
            self.plan = '{"tasks":[{"project":1,"session":"busy"}],"reason":"原会话"}'
            with patch.object(jobs, "sessions", return_value=sessions):
                row = self.run_order(self.order())
            self.assertIn("未派发", self.preview(row)["feedback"]["summary"])
        self.worker.assert_not_called()
