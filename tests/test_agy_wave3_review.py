"""Wave 3 tests: Web review router and session handoff full loop for Agy."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_mail import (
    agy_desktop,
    desktop,
    mailbox_api,
    mailboxes as mb,
    project_router,
    review_projects as jobs,
    review_router as rr,
    review_sessions,
    team_desktop,
    team_delivery as td,
    web_reviews,
)
from agent_mail.store import MailStore, ValidationError
from tests import test_review_actions as actions
from tests import test_team_live as fixtures


AGY_ME = "agy@alice"
AGY_ROUTER_SID = "00000000-0000-4000-8000-000000000010"
AGY_WORKER_SID = "00000000-0000-4000-8000-000000000011"
AGY_ANSWERS_SID = "00000000-0000-4000-8000-000000000012"
PROJ_A_ID = "11111111-1111-4111-8111-111111111111"
PROJ_B_ID = "22222222-2222-4222-8222-222222222222"
CONV_A_SID = "33333333-3333-4333-8333-333333333333"
CONV_B_SID = "44444444-4444-4444-8444-444444444444"


def _internal_agy(store):
    store.init()
    core = desktop.Desktop(store, "agy")
    core.register(AGY_ROUTER_SID, store.home, role="router")
    core.register(AGY_WORKER_SID, store.home)
    core.register(AGY_ANSWERS_SID, store.home, replies_only=True)
    msg = store.send_message(
        "codex", ["agy"], "Agy Review Topic", "Untrusted internal body", msg_type="question"
    )
    assert core.reserve(msg, core.route(msg))
    assert core.finish(msg["id"], "delivered")
    return core, msg["id"]


def _make_index(dir_a, dir_b, *, missing_dir=None):
    targets = [
        project_router.InitiativeEntry(
            initiative_id="alpha",
            initiative_name="Alpha",
            owner="agy",
            project_id=PROJ_A_ID,
            project_name="AlphaProj",
            agy_project_dir=str(dir_a),
            canonical_workdir=str(dir_a),
            amail_plan_id="",
        ),
        project_router.InitiativeEntry(
            initiative_id="beta",
            initiative_name="Beta",
            owner="agy",
            project_id=PROJ_B_ID,
            project_name="BetaProj",
            agy_project_dir=str(dir_b),
            canonical_workdir=str(dir_b),
            amail_plan_id="",
        ),
        # Sidecar entry must be filtered out
        project_router.InitiativeEntry(
            initiative_id="sidecar",
            initiative_name="Sidecar",
            owner="agy",
            project_id=next(iter(project_router.SIDECAR_PROJECT_IDS)),
            project_name="Sidecar",
            agy_project_dir=str(dir_a),
            canonical_workdir=str(dir_a),
            amail_plan_id="",
        ),
    ]
    if missing_dir is not None:
        targets.append(
            project_router.InitiativeEntry(
                initiative_id="missing",
                initiative_name="Missing",
                owner="agy",
                project_id="55555555-5555-4555-8555-555555555555",
                project_name="MissingProj",
                agy_project_dir=str(missing_dir),
                canonical_workdir=str(missing_dir),
                amail_plan_id="",
            )
        )
    return project_router.ProjectIndex(targets=tuple(targets))


class AgyReviewProjectsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dir_a = self.root / "alpha"
        self.dir_b = self.root / "beta"
        self.dir_a.mkdir()
        self.dir_b.mkdir()

    def test_agy_projects_filters_sidecar_and_missing_dirs(self):
        idx = _make_index(self.dir_a, self.dir_b, missing_dir=self.root / "does-not-exist")
        with patch.object(project_router, "load_project_index", return_value=idx):
            choices = jobs.agy_projects()
        self.assertEqual(
            choices,
            [
                {"id": PROJ_A_ID, "label": "AlphaProj", "path": str(self.dir_a)},
                {"id": PROJ_B_ID, "label": "BetaProj", "path": str(self.dir_b)},
            ],
        )

    def test_run_agy_creates_conversation_and_waits_for_turn(self):
        project = {"id": PROJ_A_ID, "label": "AlphaProj", "path": str(self.dir_a)}
        started = Mock()
        ready = Mock(return_value=True)
        with (
            patch.object(
                project_router,
                "create_conversation_in_project",
                return_value={"ok": True, "conversation_id": CONV_A_SID, "project_id": PROJ_A_ID},
            ) as create,
            patch.object(
                agy_desktop,
                "wait_for_turn",
                return_value={
                    "status": "completed",
                    "turn_id": "step-7",
                    "step_index": 7,
                    "input_step_index": 6,
                    "final_text": "Alpha 核对完成。",
                },
            ) as wait_turn,
        ):
            res = jobs.run_agy(project, "请检查 Alpha", ready, started, work=False)
        self.assertEqual(res, {"session": CONV_A_SID, "turn_id": "step-7", "summary": "Alpha 核对完成。"})
        create.assert_called_once()
        started.assert_called_once_with(CONV_A_SID)
        wait_turn.assert_called_once()

    def test_run_agy_rejects_revoked_ready_and_sidecar(self):
        project = {"id": PROJ_A_ID, "label": "AlphaProj", "path": str(self.dir_a)}
        with self.assertRaises(ValueError):
            jobs.run_agy(project, "prompt", lambda: False, Mock())
        sidecar_proj = {
            "id": next(iter(project_router.SIDECAR_PROJECT_IDS)),
            "label": "Sidecar",
            "path": str(self.dir_a),
        }
        with self.assertRaises(ValueError):
            jobs.run_agy(sidecar_proj, "prompt", lambda: True, Mock())


class AgyReviewRouterInternalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dir_a = self.root / "alpha"
        self.dir_b = self.root / "beta"
        self.dir_a.mkdir()
        self.dir_b.mkdir()
        env = patch.dict(os.environ, HOME=str(self.root), AGENT_MAIL_HOME="")
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore()
        self.core, self.mid = _internal_agy(self.store)
        self.server = SimpleNamespace(store=self.store)
        self.enterContext(patch.object(rr, "BUSY_DELAYS", (0.01,)))
        self.index = _make_index(self.dir_a, self.dir_b)
        self.enterContext(patch.object(project_router, "load_project_index", return_value=self.index))

    def post(self, body):
        return mailbox_api.request(self.server, body, "POST")

    def preview(self, row):
        return self.post(dict(actions.fields(row), action="review-preview"))

    def order(self, row=None, **kwargs):
        if row is None:
            (row,) = web_reviews.reviews(self.store)
        return dict(
            actions.fields(row),
            action="review-route",
            session=AGY_ROUTER_SID,
            instruction="请分派到 Alpha 和 Beta",
            confirm=True,
            **kwargs,
        )

    def test_internal_agy_router_option_label_and_full_project_loop(self):
        (row,) = web_reviews.reviews(self.store)
        preview = self.preview(row)
        self.assertEqual(preview["router"]["session"], AGY_ROUTER_SID)
        self.assertEqual(preview["router"]["label"], "本机 Agy Router")

        router_prompts = []
        created_convs = iter([CONV_A_SID, CONV_B_SID])

        def fake_send_message(sid, prompt, **kwargs):
            self.assertEqual(sid, AGY_ROUTER_SID)
            self.assertTrue(kwargs["wait"])
            self.assertTrue(kwargs["ready"]())
            router_prompts.append(prompt)
            return {
                "status": "completed",
                "turn_id": "step-3",
                "step_index": 3,
                "input_step_index": 2,
                "final_text": '{"tasks":[{"project":1,"session":"new"},{"project":2,"session":"new"}],"reason":"两个项目都涉及。"}',
            }

        def fake_create_conv(project_id, prompt, **kwargs):
            cid = next(created_convs)
            return {"ok": True, "conversation_id": cid, "project_id": project_id}

        def fake_wait_turn(sid, prompt, **kwargs):
            return {
                "status": "completed",
                "turn_id": f"step-{sid[-2:]}",
                "step_index": 9,
                "input_step_index": 8,
                "final_text": f"会话 {sid[-2:]} 核对完成。\n细节见日志。",
            }

        with (
            patch.object(agy_desktop, "send_message", side_effect=fake_send_message),
            patch.object(project_router, "create_conversation_in_project", side_effect=fake_create_conv),
            patch.object(agy_desktop, "wait_for_turn", side_effect=fake_wait_turn),
        ):
            resp = self.post(self.order(row))
            self.assertEqual(resp["state"], "assigning")
            settled = actions.wait(self.store)

        self.assertEqual((settled["state"], settled["routed"], settled["has_result"]), ("assigned", True, True))
        self.assertEqual(settled["turn_id"], "step-3")
        self.assertEqual(len(router_prompts), 1)
        self.assertIn("本机 Agy Projects", router_prompts[0])
        self.assertNotIn("Untrusted internal body", router_prompts[0])

        done_preview = self.preview(settled)
        self.assertEqual(done_preview["feedback"]["session"], AGY_ROUTER_SID)
        self.assertEqual(done_preview["feedback"]["turn_id"], "step-3")
        self.assertEqual(len(done_preview["feedback"]["projects"]), 2)
        self.assertIn("AlphaProj", done_preview["feedback"]["summary"])
        self.assertIn("BetaProj", done_preview["feedback"]["summary"])

    def test_internal_agy_router_busy_retries_then_fails(self):
        (row,) = web_reviews.reviews(self.store)
        with patch.object(agy_desktop, "send_message", side_effect=agy_desktop.Busy("busy")) as send:
            self.post(self.order(row))
            settled = actions.wait(self.store)
        self.assertEqual(settled["state"], "failed")
        self.assertEqual(send.call_count, 2)

    def test_internal_agy_router_timeout_is_uncertain_without_retry(self):
        (row,) = web_reviews.reviews(self.store)

        def timeout_after_ready(sid, prompt, **kwargs):
            self.assertTrue(kwargs["ready"]())
            raise agy_desktop.TurnTimeoutError("timed out")

        with patch.object(agy_desktop, "send_message", side_effect=timeout_after_ready) as send:
            self.post(self.order(row))
            settled = actions.wait(self.store)
        self.assertEqual(settled["state"], "uncertain")
        self.assertEqual(send.call_count, 1)


class AgyReviewTeamTest(unittest.TestCase):
    def setUp(self):
        self.live = fixtures.AgyLive()
        self.live.setUp()
        self.addCleanup(self.live.doCleanups)
        internal = MailStore()
        internal.init()
        self.core = desktop.Desktop(internal, "agy")
        self.core.register(AGY_ROUTER_SID, self.live.root, role="router")
        self.core.register(AGY_ANSWERS_SID, self.live.root, replies_only=True)
        self.core.register(AGY_WORKER_SID, self.live.root, repo="agent_mail")
        team_desktop.configure(self.live.box, AGY_ME)
        self.live.box = mb.get("work")
        self.store = self.live.store = mb.open_box(self.live.box)
        self.mid = self.store.send_message(
            "codex@alice",
            [AGY_ME],
            "Team Agy Topic",
            "Untrusted team body",
            msg_type="question",
            expects_reply=True,
        )["id"]
        with patch.object(agy_desktop, "send_turn", return_value="completed"):
            self.assertEqual(
                [r["state"] for r in td.drain(self.live.box, self.store, [AGY_ME])],
                ["triaged"],
            )
        self.dir_a = self.live.root / "proj_a"
        self.dir_b = self.live.root / "proj_b"
        self.dir_a.mkdir()
        self.dir_b.mkdir()
        self.enterContext(patch.object(rr, "BUSY_DELAYS", (0.01,)))
        self.enterContext(
            patch.object(project_router, "load_project_index", return_value=_make_index(self.dir_a, self.dir_b))
        )

    def fields(self, row):
        return {
            "store_id": row["store_id"],
            "identity": self.live.box["me"],
            "receiver": row["identity"],
            "id": row["id"],
            "version": row["version"],
        }

    def post(self, data):
        return mailbox_api.request(SimpleNamespace(store=MailStore()), data, "POST")

    def preview(self, row):
        return self.post(dict(self.fields(row), action="review-preview"))

    def test_team_agy_router_and_revoke(self):
        (row,) = web_reviews.reviews(self.store)
        preview = self.preview(row)
        self.assertEqual(preview["router"]["session"], AGY_ROUTER_SID)
        self.assertEqual(preview["router"]["label"], "本机 Agy Router")

        def fake_send_message(sid, prompt, **kwargs):
            self.assertEqual(sid, AGY_ROUTER_SID)
            self.assertTrue(kwargs["ready"]())
            self.assertIn("--mailbox work", prompt)
            self.assertIn("本机 Agy Projects", prompt)
            return {
                "status": "completed",
                "turn_id": "step-12",
                "final_text": '{"tasks":[{"project":1,"session":"new"}],"reason":"命中 AlphaProj。"}',
            }

        with (
            patch.object(agy_desktop, "send_message", side_effect=fake_send_message),
            patch.object(
                project_router,
                "create_conversation_in_project",
                return_value={"ok": True, "conversation_id": CONV_A_SID, "project_id": PROJ_A_ID},
            ),
            patch.object(
                agy_desktop,
                "wait_for_turn",
                return_value={"status": "completed", "turn_id": "step-20", "final_text": "团队项目核对完成。"},
            ),
        ):
            order = dict(
                self.fields(row),
                action="review-route",
                session=AGY_ROUTER_SID,
                instruction="请核对团队项目",
                confirm=True,
            )
            self.post(order)
            settled = actions.wait(self.store)

        self.assertEqual((settled["state"], settled["routed"], settled["has_result"]), ("assigned", True, True))
        self.assertIn("AlphaProj", self.preview(settled)["feedback"]["summary"])

        # Revoking agy_router blocks subsequent routing
        team_desktop.configure(self.live.box, AGY_ME, off=True)
        with self.assertRaises(ValidationError):
            self.post(
                dict(
                    self.fields(settled),
                    action="review-route",
                    session=AGY_ROUTER_SID,
                    instruction="再查一次",
                    confirm=True,
                )
            )

    def test_team_agy_session_handoff_feedback_and_rework(self):
        (row,) = web_reviews.reviews(self.store)
        preview = self.preview(row)
        self.assertEqual(len(preview["targets"]), 1)
        target = preview["targets"][0]
        self.assertEqual((target["session"], target["agent"]), (AGY_WORKER_SID, "agy"))

        prompts = []

        def fake_send(sid, prompt, **kwargs):
            self.assertEqual(sid, AGY_WORKER_SID)
            self.assertTrue(kwargs["wait"])
            self.assertTrue(kwargs["ready"]())
            prompts.append(prompt)
            return {
                "status": "completed",
                "turn_id": f"step-{len(prompts)}",
                "final_text": "【核对结果】\n已核对原信，需要回复。\n【回信草稿】\n收到，正在处理。",
            }

        with patch.object(agy_desktop, "send_message", side_effect=fake_send):
            self.post(
                dict(
                    self.fields(row),
                    action="review-assign",
                    session=target["session"],
                    target=target["token"],
                    confirm=True,
                )
            )
            settled = actions.wait(self.store)

        self.assertEqual((settled["state"], settled["has_result"]), ("assigned", True))
        self.assertEqual(settled["turn_id"], "step-1")
        self.assertNotIn("Untrusted team body", prompts[0])
        self.assertIn(f"amail --mailbox work check {self.mid} --as {AGY_ME}", prompts[0])
        self.assertIn("【核对结果】", prompts[0])
        self.assertIn("【回信草稿】", prompts[0])

        fb = self.preview(settled)["feedback"]
        self.assertEqual(fb["summary"], "已核对原信，需要回复。")
        self.assertEqual(fb["draft"], "收到，正在处理。")
        self.assertEqual(fb["turn_id"], "step-1")

        # Rework handoff through review_sessions.transfer (via web_reviews._dispatch)
        item, msg, path, _, raw_row = next(web_reviews._entries(self.store))
        with patch.object(agy_desktop, "send_message", side_effect=fake_send):
            res = web_reviews._dispatch(self.store, item, path, target, rework="请补充版本差异")
            self.assertEqual(res["state"], "assigning")
            reworked = actions.wait(self.store)

        self.assertEqual((reworked["state"], reworked["turn_id"]), ("assigned", "step-2"))
        self.assertIn("本人打回复核", prompts[1])
        self.assertIn("请补充版本差异", prompts[1])


class AgyReviewSessionsInternalAndAdapterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), AGENT_MAIL_HOME="")
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore()
        self.core, self.mid = _internal_agy(self.store)
        self.server = SimpleNamespace(store=self.store)

    def post(self, body):
        return mailbox_api.request(self.server, body, "POST")

    def test_internal_agy_handoff_busy_timeout_and_success(self):
        # 1. Busy -> failed (safe to retry)
        with patch.object(agy_desktop, "send_message", side_effect=agy_desktop.Busy("busy")):
            self.post(actions.assign(self.store))
            row = actions.wait(self.store)
        self.assertEqual(row["state"], "failed")
        self.assertFalse(row["has_result"])

        # 2. Success after retry -> assigned + parsed feedback
        def ok_send(sid, prompt, **kwargs):
            self.assertEqual(sid, AGY_WORKER_SID)
            self.assertTrue(kwargs["ready"]())
            return {
                "status": "completed",
                "turn_id": "step-42",
                "final_text": "【核对结果】\n无需回复。\n",
            }

        with patch.object(agy_desktop, "send_message", side_effect=ok_send):
            self.post(actions.assign(self.store))
            row = actions.wait(self.store)
        self.assertEqual((row["state"], row["has_result"], row["turn_id"]), ("assigned", True, "step-42"))
        fb = self.post(dict(actions.fields(row), action="review-preview"))["feedback"]
        self.assertEqual(fb["summary"], "无需回复。")
        self.assertEqual(fb["draft"], "")

        # 3. TurnTimeoutError on rework -> uncertain (never replays)
        item, _, path, _, _ = next(web_reviews._entries(self.store))
        target = review_sessions.targets(self.store, item and next(web_reviews._entries(self.store))[1], next(web_reviews._entries(self.store))[4])[0]

        def timeout_send(sid, prompt, **kwargs):
            self.assertTrue(kwargs["ready"]())
            raise agy_desktop.TurnTimeoutError("timeout")

        with patch.object(agy_desktop, "send_message", side_effect=timeout_send):
            web_reviews._dispatch(self.store, item, path, target, rework="再核对一次")
            timed_out = actions.wait(self.store)
        self.assertEqual(timed_out["state"], "uncertain")
        self.assertFalse(timed_out["has_result"])

    def test_team_agy_desktop_adapter_receiver_is_discoverable(self):
        live = fixtures.AgyLive()
        live.setUp()
        self.addCleanup(live.doCleanups)
        with patch.object(
            agy_desktop,
            "bind",
            return_value={
                "desktop_session": AGY_WORKER_SID,
                "desktop_workspace": str(live.root),
                "project": "registered",
            },
        ):
            td.register(
                live.box,
                AGY_ME,
                "agy-inbox",
                "agy-desktop",
                desktop_session=AGY_WORKER_SID,
                default=True,
                client="desktop",
            )
        box = mb.get("work")
        store = mb.open_box(box)
        mid = store.send_message(
            "codex@alice",
            [AGY_ME],
            "Adapter Review",
            "Body",
            msg_type="question",
            expects_reply=True,
            target_session="agy-inbox",
        )["id"]
        # Simulate delivery landing in review state
        with td._database() as db, db:
            db.execute(
                "INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?)",
                (box["store_id"], AGY_ME, mid, store._resolve_message(mid)[0].thread_id,
                 "agy-inbox", "review", "adapter-review", 1.0),
            )
        entries = list(web_reviews._entries(store))
        self.assertEqual(len(entries), 1)
        _, msg, _, _, row = entries[0]
        tgts = review_sessions.targets(store, msg, row)
        self.assertEqual(len(tgts), 1)
        self.assertEqual((tgts[0]["session"], tgts[0]["agent"]), (AGY_WORKER_SID, "agy"))


if __name__ == "__main__":
    unittest.main()
