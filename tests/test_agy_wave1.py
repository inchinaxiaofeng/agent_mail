"""Wave 1 tests: AGY turn completion/final text, reply gates, busy timeout, AFK, hub fallback."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail import afk, agy_desktop, desktop, project_router
from agent_mail.store import MailStore
from agent_mail.watch import save_watch_config
from tests import test_team_live as fixtures

GATE_SCRIPT = REPO_ROOT / "skills" / "agent-mail" / "scripts" / "agy_autopilot_gate.py"
_SPEC = importlib.util.spec_from_file_location("agy_autopilot_gate_wave1", GATE_SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gate)

SID = "00000000-0000-4000-8000-000000000042"


def _write_transcript(brain_dir: Path, sid: str, entries: list[dict], *, full: bool = False) -> Path:
    name = "transcript_full.jsonl" if full else "transcript.jsonl"
    path = brain_dir / sid / ".system_generated" / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for item in entries:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    return path


class AgyTurnWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self._tmp.name) / "brain"
        self.env = {
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:43210",
            "ANTIGRAVITY_CSRF_TOKEN": "tok-123",
            "ANTIGRAVITY_PROJECT_ID": "proj-1",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_send_message_skips_tool_calls_and_extracts_final_text(self) -> None:
        # Pre-existing history up to step 2
        _write_transcript(
            self.brain,
            SID,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "old"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "old reply"},
            ],
        )
        prompt = "Agent Mail check M-100"

        def fake_bridge(env, *args):
            # Simulate asynchronous turn execution writing intermediate tool_calls then final answer
            def writer():
                time.sleep(0.03)
                _write_transcript(
                    self.brain,
                    SID,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "old"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "old reply"},
                        {"step_index": 2, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": prompt},
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "tool_calls": [{"name": "run_command", "args": {}}],
                            "content": "thinking...",
                        },
                        {"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "tool output"},
                    ],
                )
                time.sleep(0.05)
                _write_transcript(
                    self.brain,
                    SID,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "old"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "old reply"},
                        {"step_index": 2, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": prompt},
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "tool_calls": [{"name": "run_command", "args": {}}],
                            "content": "thinking...",
                        },
                        {"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "tool output"},
                        {
                            "step_index": 5,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "【核对结果】\n已完成核对",
                        },
                    ],
                )

            threading.Thread(target=writer, daemon=True).start()
            return {"response": {}}

        with (
            patch.object(agy_desktop, "_lookup", return_value=(self.env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge", side_effect=fake_bridge) as mock_bridge,
        ):
            res = agy_desktop.send_message(
                SID,
                prompt,
                wait=True,
                timeout=3.0,
                poll_interval=0.02,
                brain_dir=self.brain,
            )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["turn_id"], "step-5")
        self.assertEqual(res["step_index"], 5)
        self.assertEqual(res["final_text"], "【核对结果】\n已完成核对")
        # Default as_user=False must NOT pass --as-user
        self.assertEqual(
            mock_bridge.call_args.args[1:],
            ("send-message", "--title=Agent Mail", SID, prompt),
        )

    def test_fast_completion_detected_even_when_already_idle(self) -> None:
        prompt = "Fast prompt M-200"

        def fake_bridge(env, *args):
            # Turn completes before wait_for_turn even starts polling, GetConversation stays IDLE
            _write_transcript(
                self.brain,
                SID,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "content": "Instant answer",
                    },
                ],
            )
            return {"success": True}

        with (
            patch.object(agy_desktop, "_lookup", return_value=(self.env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge", side_effect=fake_bridge) as mock_bridge,
        ):
            res = agy_desktop.send_message(
                SID,
                prompt,
                as_user=True,
                model="pro",
                wait=True,
                timeout=2.0,
                poll_interval=0.02,
                brain_dir=self.brain,
            )

        self.assertEqual(res["turn_id"], "step-1")
        self.assertEqual(res["final_text"], "Instant answer")
        self.assertEqual(
            mock_bridge.call_args.args[1:],
            ("send-message", "--as-user", "--model=pro", SID, prompt),
        )

    def test_truncated_content_hydrated_from_transcript_full(self) -> None:
        prompt = "Long answer check M-201"
        _write_transcript(
            self.brain,
            SID,
            [
                {"step_index": 0, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": prompt},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "truncated...",
                    "truncated_fields": ["content"],
                },
            ],
        )
        _write_transcript(
            self.brain,
            SID,
            [
                {"step_index": 0, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": prompt},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "FULL UNTRUNCATED ANSWER",
                },
            ],
            full=True,
        )
        with patch.object(agy_desktop, "_lookup", return_value=(self.env, "RUN_STATE_IDLE")):
            res = agy_desktop.wait_for_turn(
                SID,
                prompt,
                baseline_step_index=-1,
                timeout=1.0,
                poll_interval=0.02,
                brain_dir=self.brain,
            )
        self.assertEqual(res["turn_id"], "step-1")
        self.assertEqual(res["final_text"], "FULL UNTRUNCATED ANSWER")

    def test_busy_before_enqueue_vs_timeout_after_enqueue(self) -> None:
        with (
            patch.object(agy_desktop, "_lookup", return_value=(self.env, "RUN_STATE_RUNNING")),
            patch.object(agy_desktop, "_bridge") as mock_bridge,
        ):
            with self.assertRaises(agy_desktop.Busy):
                agy_desktop.send_message(SID, "hello", wait=True, timeout=0.1, brain_dir=self.brain)
            mock_bridge.assert_not_called()

        with (
            patch.object(agy_desktop, "_lookup", return_value=(self.env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge", return_value={"response": {}}),
        ):
            with self.assertRaises(agy_desktop.TurnTimeoutError):
                agy_desktop.send_message(
                    SID,
                    "never-completes",
                    wait=True,
                    timeout=0.08,
                    poll_interval=0.02,
                    brain_dir=self.brain,
                )

    def test_verify_workspace_and_hub_credentials_fallback(self) -> None:
        ws = Path(self._tmp.name) / "ws"
        ws.mkdir()
        meta = {
            "response": {
                "conversationMetadata": {
                    "metadata": {
                        "projectId": "proj-1",
                        "workspaceUris": [ws.resolve().as_uri()],
                    }
                }
            }
        }
        with (
            patch.object(agy_desktop, "_lookup", return_value=(self.env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge", return_value=meta),
        ):
            self.assertTrue(agy_desktop.verify(SID, str(ws)))
            self.assertFalse(agy_desktop.verify("not-a-uuid", str(ws)))

        fake_hub = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:51234", "ANTIGRAVITY_CSRF_TOKEN": "hub-tok"}
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(agy_desktop, "_hubs", return_value=iter([fake_hub])),
        ):
            addr, tok = agy_desktop.resolve_ls_credentials()
            self.assertEqual((addr, tok), ("127.0.0.1:51234", "hub-tok"))


class AgyDispatchAfkTest(unittest.TestCase):
    setUp = fixtures.AgyLive.setUp

    def test_dispatch_appends_afk_notice_when_enabled(self) -> None:
        from agent_mail import team_delivery as td

        sid = "00000000-0000-4000-8000-000000000002"
        with patch.object(
            agy_desktop,
            "bind",
            return_value=dict(desktop_session=sid, desktop_workspace=str(self.root), project="registered"),
        ):
            td.register(self.box, "agy@alice", "agy-inbox", "agy-desktop", desktop_session=sid, default=True, client="desktop")
        self.store.send_message(
            "codex@alice",
            ["agy@alice"],
            "Check",
            "Body",
            msg_type="question",
            expects_reply=True,
            target_session="agy-inbox",
        )
        afk.switch(self.store.home, "/afk:on")
        env = {"ANTIGRAVITY_PROJECT_ID": "registered"}
        with (
            patch.object(agy_desktop, "_workspace", return_value=self.root),
            patch.object(agy_desktop, "_lookup", return_value=(env, "RUN_STATE_IDLE")),
            patch.object(agy_desktop, "_bridge", return_value={"response": {}}) as rpc,
        ):
            rows = td.drain(self.box, self.store, ["agy@alice"])
        self.assertEqual([r["state"] for r in rows], ["queued"])
        prompt = rpc.call_args.args[-1]
        self.assertIn(afk.NOTICE, prompt)
        self.assertEqual(prompt.count(afk.NOTICE), 1)


class AgyGateWave1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "mail_home"
        self.state_dir = self.root / "state"
        self.store = MailStore(home=self.home)
        self.store.init()
        save_watch_config(
            {
                "sync_before_poll": False,
                "agents": {
                    "agy": {
                        "consumer": "agy-sidecar",
                        "enabled": True,
                        "unmatched_policy": "spawn",
                    }
                },
            },
            home=self.home,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reply_authorization_gates_worker_and_project_prompts(self) -> None:
        msg_codex = {
            "id": "M-CODEX-1",
            "thread_id": "T-1",
            "from": "codex",
            "to": ["agy"],
            "cc": [],
            "subject": "Review design",
            "type": "question",
        }
        msg_cc = {**msg_codex, "cc": ["cc"]}
        proj = {"project_name": "AgentMail", "initiative_id": "agent-mail", "reason": "repo_name"}

        # 1) Default (unset) -> readonly
        with patch.dict(os.environ, {}, clear=True):
            wp = gate.build_worker_prompt(msg_codex, "agy", self.home)
            pp = gate.build_project_prompt(msg_codex, proj, "agy", self.home)
            self.assertIn("禁止直接回复发信人", wp)
            self.assertNotIn("用户授权按需答复", wp)
            self.assertIn("禁止直接回复发信人", pp)
            self.assertNotIn("amail reply", pp)

        # 2) ALLOW_REPLIES=1 without CODEX_INTERNAL -> standard reply
        with patch.dict(os.environ, {"AGENT_MAIL_AGY_ALLOW_REPLIES": "1"}, clear=True):
            wp = gate.build_worker_prompt(msg_codex, "agy", self.home)
            pp = gate.build_project_prompt(msg_codex, proj, "agy", self.home)
            self.assertIn("用户授权按需答复", wp)
            self.assertNotIn("与 codex 直接开展内部讨论", wp)
            self.assertIn("用户授权按需答复", pp)
            # CC present forces readonly
            wp_cc = gate.build_worker_prompt(msg_cc, "agy", self.home)
            self.assertIn("禁止直接回复发信人", wp_cc)

        # 3) ALLOW_REPLIES=1 + CODEX_INTERNAL=1 -> codex internal discussion
        with patch.dict(
            os.environ,
            {
                "AGENT_MAIL_AGY_ALLOW_REPLIES": "1",
                "AGENT_MAIL_AGY_CODEX_INTERNAL": "1",
            },
            clear=True,
        ):
            wp = gate.build_worker_prompt(msg_codex, "agy", self.home)
            pp = gate.build_project_prompt(msg_codex, proj, "agy", self.home)
            self.assertIn("与 codex 直接开展内部讨论", wp)
            self.assertIn("与 codex 直接开展内部讨论", pp)

    def test_afk_appended_to_worker_project_and_autopilot_prompts(self) -> None:
        msg = {
            "id": "M-AFK-1",
            "thread_id": "T-AFK",
            "from": "codex",
            "to": ["agy"],
            "subject": "AFK test",
            "type": "question",
        }
        proj = {"project_name": "AgentMail", "initiative_id": "agent-mail", "reason": "repo_name"}
        # Off by default
        self.assertNotIn(afk.NOTICE, gate.build_worker_prompt(msg, "agy", self.home))
        self.assertNotIn(afk.NOTICE, gate.build_project_prompt(msg, proj, "agy", self.home))
        self.assertNotIn(afk.NOTICE, gate.build_autopilot_prompt([msg], "agy", self.home))

        # Enabled
        afk.switch(self.home, "/afk:on")
        for text in (
            gate.build_worker_prompt(msg, "agy", self.home),
            gate.build_project_prompt(msg, proj, "agy", self.home),
            gate.build_autopilot_prompt([msg], "agy", self.home),
        ):
            self.assertIn(afk.NOTICE, text)
            self.assertEqual(text.count(afk.NOTICE), 1)

    def test_busy_30min_timeout_transitions_to_review_and_notifies(self) -> None:
        conv_worker = "11111111-1111-4111-8111-111111111111"
        conv_router = "22222222-2222-4222-8222-222222222222"
        sessions_path = self.state_dir / "sessions.json"
        sessions_path.parent.mkdir(parents=True, exist_ok=True)
        sessions_path.write_text(
            json.dumps(
                {
                    "router": conv_router,
                    "sessions": {
                        conv_worker: {"project": "AgentMail", "keywords": ["amail"]},
                        conv_router: {"project": "router", "keywords": []},
                    },
                }
            ),
            encoding="utf-8",
        )
        msg = self.store.send_message(
            "codex",
            ["agy"],
            "Busy test",
            "Body",
            msg_type="question",
            expects_reply=True,
            repo="AgentMail",
        )
        mid = msg["id"]
        notified: list[tuple[str, str, str]] = []

        def fake_notify(title: str, subtitle: str, body: str) -> bool:
            notified.append((title, subtitle, body))
            return True

        # Pass 1 at t=1000: busy -> records busy_since, state=busy, no alert
        res1 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1000.0,
            sessions_file=sessions_path,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
            notifier=fake_notify,
            busy_timeout_seconds=1800.0,
        )
        self.assertEqual(res1["action"], "deferred")
        self.assertEqual(res1["busy_reviews"], [])
        self.assertEqual(notified, [])
        st1 = gate.load_dispatch_state(self.state_dir / "dispatch_state.json")
        self.assertEqual(st1.get("busy_since", {}).get(mid), 1000.0)

        # Pass 2 at t=2799 (< 1800s): still busy, no alert
        res2 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=2799.0,
            sessions_file=sessions_path,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
            notifier=fake_notify,
            busy_timeout_seconds=1800.0,
        )
        self.assertEqual(res2["busy_reviews"], [])
        self.assertEqual(notified, [])

        # Pass 3 at t=2800 (>= 1800s): transitions to review, notifies, clears busy_since
        res3 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=2800.0,
            sessions_file=sessions_path,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
            notifier=fake_notify,
            busy_timeout_seconds=1800.0,
        )
        self.assertEqual(len(res3["busy_reviews"]), 1)
        self.assertEqual(res3["busy_reviews"][0]["msg_id"], mid)
        self.assertEqual(len(notified), 1)
        self.assertIn("投递待核", notified[0][0])

        # Verify desktop core state is 'review' and busy_since is cleared
        core = desktop.Desktop(self.store, "agy", readonly=True)
        deliveries = {d["mid"]: d for d in core.status()["deliveries"]}
        self.assertEqual(deliveries[mid]["state"], "review")
        st3 = gate.load_dispatch_state(self.state_dir / "dispatch_state.json")
        self.assertNotIn(mid, st3.get("busy_since", {}))

    def test_hub_fallback_in_gate_and_project_router(self) -> None:
        fake_hub = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59999", "ANTIGRAVITY_CSRF_TOKEN": "hub-secret"}

        class _FakeResp:
            def __init__(self, body: dict):
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(agy_desktop, "_hubs", return_value=iter([fake_hub])),
            patch.object(
                gate.urllib.request,
                "urlopen",
                return_value=_FakeResp({"annotations": {"archived": False}, "state": {"runState": "RUN_STATE_IDLE"}}),
            ) as mock_open,
        ):
            st = gate.get_conversation_state(SID)
            self.assertEqual(st["status"], "idle")
            req = mock_open.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:59999/product.v1.ConversationService/GetConversation")
            self.assertEqual(req.get_header("X-antigravity-csrf-token"), "hub-secret")

        class _FakeOpener:
            def __init__(self) -> None:
                self.req = None

            def open(self, req, timeout=None):
                self.req = req
                return _FakeResp({"conversation": {"id": SID}})

        fake_opener = _FakeOpener()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(agy_desktop, "_hubs", return_value=iter([fake_hub])),
            patch.object(
                project_router.urllib.request,
                "build_opener",
                return_value=fake_opener,
            ),
        ):
            res = project_router.create_conversation_in_project("proj-abc", "hello")
            self.assertTrue(res["ok"])
            self.assertEqual(res["conversation_id"], SID)
            req = fake_opener.req
            self.assertEqual(req.full_url, "http://127.0.0.1:59999/product.v1.ConversationService/CreateConversation")


if __name__ == "__main__":
    unittest.main()
