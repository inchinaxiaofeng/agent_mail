"""Decision API against real isolated stores. No production sender, receiver or model."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_mail import ai_mail, desktop, mailbox_api, review_sessions, web_reviews
from agent_mail import mailboxes as mb
from agent_mail import team_delivery as td
from agent_mail.exchange import Exchange
from agent_mail.store import MailStore, ValidationError
from tests import test_team_live as fixtures
from tests.test_web import _LiveWebServerMixin


def internal(store):
    store.init()
    core = desktop.Desktop(store, "codex")
    core.register("hub", store.home, role="router")
    core.register("worker", store.home)
    core.register("answers", store.home, replies_only=True)
    msg = store.send_message(
        "agy", ["codex"], "Question", "Please check?", msg_type="question"
    )
    assert core.reserve(msg, core.route(msg))
    assert core.finish(msg["id"], "delivered")
    return core, msg["id"]


def fields(row):
    return {
        "store_id": row["store_id"],
        "identity": "human" if row["store_id"] == "internal" else fixtures.PEER,
        "receiver": row["identity"],
        "id": row["id"],
        "version": row["version"],
    }


def reply(row):
    return dict(
        **fields(row),
        action="review-reply",
        confirm=True,
        from_agent=row["identity"],
        to=row["from"],
        reply_to=row["id"],
        body="Human reviewed this.",
    )


def assign(store):
    (row,) = web_reviews.reviews(store)
    body = fields(row)
    result = web_reviews.review_action(store, dict(body, action="review-preview"))
    (option,) = result["targets"]
    return dict(
        body,
        action="review-assign",
        target=option["token"],
        session=option["session"],
        confirm=True,
    )


def wait(store):
    for _ in range(100):
        rows = web_reviews.reviews(store)
        if rows and rows[0]["state"] != "assigning":
            return rows[0]
        time.sleep(0.02)
    raise AssertionError("Delivery did not settle")


class Internal(unittest.TestCase, _LiveWebServerMixin):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), AGENT_MAIL_HOME="")
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore()
        self.core, self.mid = internal(self.store)
        self.server = SimpleNamespace(store=self.store)

    def post(self, body):
        return mailbox_api.request(self.server, body, "POST")

    def item(self, history=False):
        (row,) = mailbox_api.request(self.server, {}, "GET")[
            "internal_history" if history else "internal_reviews"
        ]
        return row

    def test_actual_legacy_marker_restored_without_delivery(self):
        msg = self.store._resolve_message(self.mid)[0]
        (row,) = web_reviews._deliveries(self.store, None)
        import hashlib

        original = hashlib.sha256(
            json.dumps([dict(row), msg.to_dict()], sort_keys=True).encode()
        ).hexdigest()
        marker = self.store.tmp_dir / "web-reviewed" / original
        marker.parent.mkdir()
        marker.touch()
        before = self.store.read_message(self.mid, agent_id="codex")
        with patch.object(td, "_codex_turn") as send:
            old = self.item(True)
            self.assertEqual(old["state"], "reviewed")
            self.post(dict(fields(old), action="review-reopen"))
            self.assertEqual(self.item()["state"], "open")
            self.assertTrue(marker.is_file())
            send.assert_not_called()
        self.assertEqual(before, self.store.read_message(self.mid, agent_id="codex"))

    def test_snooze_persists_then_returns_without_delivery(self):
        before = self.store.read_message(self.mid, agent_id="codex")
        first = dict(fields(self.item()), action="review-later")
        for minutes in (None, 0, True, -1, 3.5, "15", 1441):
            with self.assertRaises(ValidationError):
                self.post(dict(first, minutes=minutes))
        with patch.object(td, "_codex_turn") as send:
            due = self.post(dict(first, minutes=15))["remind_at"]
            self.assertFalse(web_reviews.reviews(self.store))
            self.assertEqual(self.item(True)["state"], "snoozed")
            self.assertEqual(self.item(True)["remind_at"], due)
            with self.assertRaises(ValidationError):
                self.post(dict(first, minutes=60))
            # Advancing the process clock also moves the monotonic ID generator.
            # Limit simulated time to the module that checks reminder deadlines.
            with patch.object(web_reviews, "time", SimpleNamespace(time=lambda: due)):
                current = web_reviews.reviews(MailStore())[0]
                self.assertEqual(current["state"], "due")
                self.assertEqual(current["remind_at"], due)
                self.post(dict(fields(current), action="review-later", minutes=60))
                self.post(dict(fields(self.item(True)), action="review-reopen"))
                self.assertEqual(self.item()["state"], "open")
            send.assert_not_called()
        self.assertEqual(before, self.store.read_message(self.mid, agent_id="codex"))

    def test_ignore_requires_reason_and_is_reversible(self):
        action = dict(fields(self.item()), action="review-ignore")
        with self.assertRaises(ValidationError):
            self.post(dict(action, note="  "))
        self.post(dict(action, note="已电话确认"))
        hist = self.item(True)
        self.assertEqual(hist["state"], "ignored")
        self.assertFalse(self.store.list_inbox("codex", unreplied_only=True))
        current = self.store.read_message(self.mid, agent_id="codex")
        self.assertFalse(
            current["needs_reply"]
            or current["is_replied"]
            or current["is_acked"]
            or current["is_read"]
        )
        from agent_mail.web import AgentMailWebAPI

        api = AgentMailWebAPI(self.store, "codex")
        self.assertFalse(api.list_messages(agent="codex", view="attention")["messages"])
        self.assertEqual(api.get_overview(agent="codex")["counts"]["attention"], 0)
        self.assertEqual(api.get_overview(agent="codex")["counts"]["unread"], 1)
        info = self.post(dict(fields(hist), action="review-preview"))
        self.assertEqual(info["events"][-1]["note"], "已电话确认")
        self.post(dict(fields(hist), action="review-reopen"))
        self.assertEqual(len(self.store.list_inbox("codex", unreplied_only=True)), 1)
        self.assertEqual(api.get_overview(agent="codex")["counts"]["attention"], 1)
        self.assertEqual(self.item()["state"], "open")
        self.assertEqual(self.core.delivery(self.mid)["state"], "triaged")
        self.assertFalse(self.store.read_message(self.mid, agent_id="codex")["is_read"])

    def test_double_click_and_wrong_scope(self):
        body = reply(self.item())
        for change in (
            {"receiver": "agy"},
            {"identity": "codex"},
            {"to": "cc"},
            {"from_agent": "agy"},
            {"confirm": False},
            {"reply_to": "x"},
            {"body": " "},
            {"cc": ["cc"]},
        ):
            with self.assertRaises(ValidationError):
                self.post(dict(body, **change))

        def send(_):
            try:
                return self.post(body)["state"]
            except ValidationError:
                return "stale"

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(send, range(2)), ["handled", "stale"])
        replies = [m for m in self.store._iter_messages() if m.reply_to == self.mid]
        self.assertEqual(
            [(m.from_agent, m.to, m.cc) for m in replies], [("codex", ["agy"], [])]
        )
        self.assertEqual(self.item(True)["reply"], replies[0].id)

    def test_backend_refusal_visible_and_origin_required(self):
        body = reply(self.item())
        with patch.object(
            self.store, "send_message", side_effect=ValidationError("denied")
        ):
            self.assertEqual(self.post(body)["state"], "failed")
        self.assertEqual(self.item()["state"], "failed")
        server, thread, url = self._start_server(self.store.home)
        self.addCleanup(self._stop_server, server, thread)
        for origin in ({}, {"Origin": "https://other.example"}):
            status, _, _ = self._request_raw(
                url,
                "POST",
                "/api/mailboxes",
                json.dumps(reply(self.item())).encode(),
                {"Content-Type": "application/json", "X-Amail": "mailboxes", **origin},
            )
            self.assertEqual(status, 403)
        self.assertEqual(len(list(self.store._iter_messages())), 1)

    def test_registered_only_and_revocation(self):
        data = assign(self.store)
        self.assertEqual(data["session"], "worker")
        for sid in ("answers", "hub", "absent"):
            with self.assertRaises(ValidationError):
                self.post(dict(data, session=sid))
        self.core.unregister("worker")
        with self.assertRaises(ValidationError):
            self.post(data)
        self.assertEqual(self.item()["state"], "open")

    def test_return_delivers_owner_note_to_same_session_once(self):
        prompts = []

        def turn(sid, workspace, prompt, ready, *, receipt):
            self.assertEqual(sid, "worker")
            self.assertTrue(ready())
            prompts.append(prompt)
            receipt.update(turn_id=str(len(prompts)), final_text="已核实第%d轮" % len(prompts))
            return "completed"

        with patch.object(td, "_codex_turn", side_effect=turn):
            self.post(assign(self.store))
            row = wait(self.store)
            self.assertTrue(self.post(dict(fields(row), action="review-preview"))["can_rework"])
            self.store.mark_messages("codex", [self.mid], read=True, archive=True)
            row = self.item()
            self.assertTrue(row["has_result"])
            redo = dict(fields(row), action="review-confirm", decision="open",
                        note="请再查验分支", rework=True)
            self.post(redo)
            with self.assertRaises(ValidationError):
                self.post(redo)
            result = wait(self.store)
            self.assertEqual(len(prompts), 2)
            self.assertIn("请再查验分支", prompts[-1])
            self.assertTrue(result["has_result"])
            self.assertEqual(result["target"], row["target"])
            self.assertEqual(self.post(dict(fields(result), action="review-preview"))
                             ["feedback"]["summary"], "已核实第2轮")
            with patch.object(td, "_codex_turn", return_value="waiting"):
                self.post(dict(redo, **fields(result)))
                self.assertEqual(wait(self.store)["state"], "failed")

    def test_dispatch_busy_completed_and_confirmed(self):
        data = assign(self.store)
        with patch.object(td, "_codex_turn", return_value="waiting"):
            self.post(data)
            self.assertEqual(wait(self.store)["state"], "failed")
        data = assign(self.store)

        def turn(sid, workspace, prompt, ready, *, receipt):
            self.assertEqual((sid, workspace), ("worker", str(self.store.home)))
            self.assertNotIn("Please check?", prompt)
            self.assertIn(self.mid, prompt)
            self.assertTrue(ready())
            with patch.dict(os.environ, CODEX_THREAD_ID="worker"):
                self.assertEqual(
                    ai_mail.check(self.store, "codex", self.mid)["state"], "read-only"
                )
                with self.assertRaises(ValidationError):
                    ai_mail.answer(self.store, "codex", self.mid, "not authorized")
            with patch.dict(os.environ, CODEX_THREAD_ID="answers"):
                self.assertEqual(
                    ai_mail.check(self.store, "codex", self.mid)["state"],
                    "wrong-session",
                )
            receipt["turn_id"] = "verified-turn"
            return "completed"

        with patch.object(td, "_codex_turn", side_effect=turn) as dispatch:
            self.post(data)
            with self.assertRaises(ValidationError):
                self.post(data)
            item = wait(self.store)
            self.assertEqual(item["state"], "assigned")
            dispatch.assert_called_once()
        self.post(
            dict(
                fields(item),
                action="review-confirm",
                decision="handled",
                note="已在目标会话核对结论",
            )
        )
        self.assertEqual(self.item(True)["state"], "handled")
        with patch.dict(os.environ, CODEX_THREAD_ID="worker"):
            self.assertEqual(
                ai_mail.check(self.store, "codex", self.mid)["state"], "wrong-session"
            )

    def test_unknown_dispatch_not_replayed(self):
        def timeout(sid, workspace, prompt, ready, *, receipt):
            self.assertTrue(ready())
            raise TimeoutError("secret")

        with patch.object(td, "_codex_turn", side_effect=timeout) as dispatch:
            self.post(assign(self.store))
            item = wait(self.store)
            self.assertEqual(item["state"], "uncertain")
            preview = self.post(dict(fields(item), action="review-preview"))
            self.assertNotIn("secret", str(preview))
            self.assertFalse(preview["targets"])
            with self.assertRaises(ValidationError):
                self.post(reply(item))
            dispatch.assert_called_once()

    def test_no_approval_from_body_or_wrong_owner(self):
        self.core.bind(self.mid, "answers", "agy")
        row = fields(self.item())
        self.assertFalse(self.post(dict(row, action="review-preview"))["targets"])
        with self.assertRaises(ValidationError):
            self.post(
                dict(
                    row,
                    action="review-assign",
                    session="answers",
                    target="fake",
                    confirm=True,
                )
            )

    def test_revoked_before_send(self):
        data = assign(self.store)
        with patch.object(td.codex_transport, "private_server") as server:
            transport = server.return_value.__enter__.return_value
            transport.check.side_effect = lambda *_: self.core.unregister("worker")
            self.post(data)
            self.assertEqual(wait(self.store)["state"], "failed")
            transport.check.assert_called_once()
            transport.send.assert_not_called()

    def test_agy_submission_is_not_acceptance(self):
        gate = Mock()
        gate._extract_metadata_workspace_paths.return_value = [self.root]
        gate.send_agentapi_message.return_value = {"ok": True}
        env = {
            "url": "http://127.0.0.1:1",
            "ls_address": "127.0.0.1:1",
            "csrf_token": "fixture",
        }
        ready = Mock(return_value=True)

        def submit():
            return review_sessions._agy("worker", str(self.root), "read-only", ready)

        with (
            patch("agent_mail.watch._resolve_agy_desktop_env", return_value=env),
            patch.object(
                review_sessions.importlib.util,
                "spec_from_file_location",
                return_value=Mock(),
            ),
            patch.object(
                review_sessions.importlib.util, "module_from_spec", return_value=gate
            ),
        ):
            gate.get_conversation_state.return_value = {"status": "busy"}
            self.assertEqual(submit(), "failed")
            ready.assert_not_called()
            gate.send_agentapi_message.assert_not_called()
            gate.get_conversation_state.return_value = {"status": "idle"}
            self.assertEqual(submit(), "awaiting")
            gate.send_agentapi_message.assert_called_once_with("worker", "read-only")
            gate._extract_metadata_workspace_paths.return_value = [self.root.parent]
            self.assertEqual(submit(), "failed")
            ready.assert_called_once()

    def test_remote_reply_prevents_second_send(self):
        with patch.object(ai_mail, "_remote_reply", return_value="A" * 26):
            self.assertEqual(self.post(reply(self.item()))["state"], "uncertain")
        self.assertEqual(self.item()["reply"], "A" * 26)
        self.assertEqual(len(list(self.store._iter_messages())), 1)

    def test_unavailable_receipt_retains_id(self):
        with patch.object(ai_mail, "_local_delivery", side_effect=OSError):
            result = self.post(reply(self.item()))
        self.assertEqual(result["state"], "pending")
        self.assertEqual(self.item(True)["reply"], result["reply"])
        self.assertEqual(len(list(self.store._iter_messages())), 2)

    def test_refused_worker_start(self):
        data = assign(self.store)
        with patch.object(web_reviews.Thread, "start", side_effect=RuntimeError):
            self.assertEqual(self.post(data)["state"], "failed")
        self.assertEqual(self.item()["state"], "failed")


class Signed(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.Live()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.store = fixture.store
        self.mid = fixture.ask("Please check?", expects=False)
        self.assertEqual(fixture.drain(), ["quiet"])

    def action(self, data):
        return self.fixture.web(**data)

    def test_pending_recovery_exact_id(self):
        (row,) = web_reviews.reviews(self.store)
        with patch.object(Exchange, "commit", side_effect=ValidationError("offline")):
            result = self.action(reply(row))
        self.assertEqual(result["state"], "pending")
        (current,) = web_reviews.reviews(self.store)
        self.assertEqual(current["reply"], result["reply"])
        with self.assertRaises(ValidationError):
            self.action(reply(current))
        self.assertEqual(mb.sync(self.fixture.box)["published"], 1)
        active, history = web_reviews.lists(self.store)
        self.assertFalse(active)
        self.assertEqual(
            (history[0]["state"], history[0]["reply"]), ("handled", result["reply"])
        )
        self.assertIn(result["reply"], td.VerifiedInbox(self.store).messages)
        self.assertEqual(self.fixture.drain(), [])

    def test_one_verified_answer_explicitly_covers_an_earlier_question(self):
        other = self.fixture.ask("Other topic?", expects=False)
        follow = self.fixture.ask("Follow up?", parent=self.mid, expects=False)
        self.assertEqual(self.fixture.drain(), ["quiet", "quiet"])
        rows = {row["id"]: row for row in web_reviews.reviews(self.store)}
        sent = self.action(reply(rows[follow]))
        self.assertEqual(sent["receipt"], "verified")
        review = dict(fields(rows[self.mid]), action="review-preview")
        (option,) = self.action(review)["answers"]
        self.assertEqual(option["id"], sent["reply"])
        self.assertIn("Human reviewed", option["body"])
        link = dict(review, action="review-cover", reply=option["id"], confirm=True)
        for bad in (
            dict(link, confirm=False),
            dict(link, reply=self.mid),
            dict(link, **fields(rows[other])),
        ):
            with self.assertRaises(ValidationError):
                self.action(bad)
        self.assertEqual(self.action(link)["state"], "covered")
        active, history = web_reviews.lists(self.store)
        self.assertEqual([item["id"] for item in active], [other])
        self.assertEqual({item["reply"] for item in history}, {sent["reply"]})
        self.assertEqual(
            len(
                [
                    m
                    for m in self.store._iter_messages()
                    if m.from_agent == fixtures.ME and m.reply_to
                ]
            ),
            1,
        )
        pending = self.store.list_inbox(fixtures.ME, unreplied_only=True)
        self.assertEqual([m["id"] for m in pending], [other])
        old = next(item for item in history if item["state"] == "covered")
        self.action(dict(fields(old), action="review-reopen"))
        self.assertEqual(
            {item["id"] for item in web_reviews.reviews(self.store)}, {other, self.mid}
        )

    def test_signed_target_check(self):
        session = "11111111-2222-4333-8444-555555555555"
        td.register(
            self.fixture.box, fixtures.ME, session, "codex-desktop", message=self.mid
        )
        data = assign(self.store)
        self.assertEqual(data["session"], session)

        def turn(sid, workspace, prompt, ready, *, receipt):
            self.assertTrue(ready())
            self.assertIn("--mailbox work", prompt)
            receipt["turn_id"] = "verified-turn"
            return "completed"

        with patch.object(td, "_codex_turn", side_effect=turn):
            self.action(data)
            self.assertEqual(wait(self.store)["state"], "assigned")
        self.assertEqual(self.fixture.drain(), [])


class Browser(unittest.TestCase, _LiveWebServerMixin):
    @unittest.skipUnless(os.getenv("AMAIL_BROWSER_TEST"), "optional Playwright")
    def test_replan(self):
        def planning(sid, workspace, prompt, reserve, *, receipt):
            self.assertTrue(reserve())
            self.assertIn("只回复最小配置。", prompt)
            receipt.update(turn_id="test", final_text='{"action":"reply","text":"这是新方案。"}')
            return "completed"

        for mode, decision, answer in (("web", "approve", "这是新方案。"),
                                       ("float", "reject", "本人已审核并拒绝本次请求。")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, HOME=str(Path(tmp).resolve()), AGENT_MAIL_HOME=""
            ), patch.object(td, "_codex_turn", side_effect=planning) as plan:
                store = MailStore()
                _, mid = internal(store)
                server, thread, url = self._start_server(store.home)
                try:
                    subprocess.run(["node", str(Path(__file__).with_name("review_browser.cjs")),
                                    url, mode, decision], check=True, timeout=40,
                                   env=dict(os.environ, HOME=os.environ["AMAIL_BROWSER_TEST"]))
                    plan.assert_called_once()
                    replies = [m for m in store._iter_messages() if m.reply_to == mid]
                    self.assertEqual([(m.to, m.body.strip()) for m in replies], [(["agy"], answer)])
                finally:
                    self._stop_server(server, thread)

    @unittest.skipUnless(os.getenv("AMAIL_BROWSER_TEST"), "optional Playwright")
    def test_review_badge(self):
        subprocess.run(
            ["node", str(Path(__file__).with_name("review_badge.cjs"))],
            check=True,
            timeout=55,
            env=dict(os.environ, HOME=os.environ["AMAIL_BROWSER_TEST"]),
        )

    @unittest.skipUnless(os.getenv("AMAIL_BROWSER_TEST"), "optional Playwright")
    def test_review_flow(self):
        for mode in ("web", "float"):
            with (
                self.subTest(mode=mode),
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(
                    os.environ, HOME=str(Path(tmp).resolve()), AGENT_MAIL_HOME=""
                ),
            ):
                store = MailStore()
                _, mid = internal(store)
                (old,) = web_reviews.reviews(store)
                web_reviews.review_action(
                    store, dict(fields(old), action="review-done")
                )
                server, thread, url = self._start_server(store.home)
                try:
                    with patch.object(
                        td, "_codex_turn", return_value="waiting"
                    ) as send:
                        subprocess.run(
                            [
                                "node",
                                str(Path(__file__).with_name("review_browser.cjs")),
                                url,
                                mode,
                            ],
                            check=True,
                            timeout=50,
                            env=dict(os.environ, HOME=os.environ["AMAIL_BROWSER_TEST"]),
                        )
                        send.assert_called_once()
                    self.assertEqual(
                        [
                            (m.to, m.body.strip())
                            for m in store._iter_messages()
                            if m.reply_to == mid
                        ],
                        [(["agy"], "Confirmed answer")],
                    )
                    msg = store.read_message(mid, agent_id="codex")
                    self.assertFalse(
                        msg["is_acked"] or msg["is_archived"] or msg["is_read"]
                    )
                finally:
                    self._stop_server(server, thread)
