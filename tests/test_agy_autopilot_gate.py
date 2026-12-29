"""Tests for agy_autopilot_gate.py (zero-token Antigravity scheduled sidecar gate)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_mail.desktop import Desktop
from agent_mail.store import MailStore

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "skills" / "agent-mail" / "scripts" / "agy_autopilot_gate.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load_module("agy_autopilot_gate", GATE_SCRIPT)


class AutopilotGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "mail_home"
        self.state_dir = self.root / "autopilot_state"
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.local = self.home / "watch.local.json"
        self.local.write_text(json.dumps({"agents": {"agy": {
            "consumer": "agy-sidecar", "adapter": "agy-desktop",
            "unmatched_policy": "spawn", "allow_redispatch": True,
        }}}))

    def _snapshot_tree(self, folder: Path) -> dict:
        if not folder.exists():
            return {}
        snap = {}
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                snap[str(p.relative_to(folder))] = p.read_bytes()
        return snap

    def _make_fake_agentapi(self, name: str, exit_code: int = 0) -> tuple[Path, Path]:
        log_path = self.root / f"agentapi_calls_{name}.json"
        bin_path = self.root / f"fake_agentapi_{name}.py"
        script = (
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"log_path = pathlib.Path({str(log_path)!r})\n"
            "records = json.loads(log_path.read_text(encoding='utf-8')) if log_path.exists() else []\n"
            "records.append(sys.argv[1:])\n"
            "log_path.write_text(json.dumps(records, ensure_ascii=False), encoding='utf-8')\n"
            f"if {exit_code} != 0:\n"
            "    sys.stderr.write('simulated agentapi failure\\n')\n"
            f"sys.exit({exit_code})\n"
        )
        bin_path.write_text(script, encoding="utf-8")
        bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)
        return bin_path, log_path

    def test_local_ownership_and_registered_session_precedence(self):
        msg = self.store.send_message("codex", "agy", "Review", "Please check", msg_type="question")
        self.local.unlink()
        self.store.register_agent("agy")
        def check():
            return gate.run_gate(self.store, "agy", self.state_dir,
                                 launcher=lambda *a, **kw: self.fail("unexpected launch"))
        self.assertEqual(check()["action"], "not_registered")
        self.local.write_text('{"agents":{"agy":{"adapter":"agy-desktop"}}}')
        self.assertEqual(check()["action"], "not_registered")
        entry = {"consumer": "agy-sidecar", "enabled": False}
        self.local.write_text(json.dumps({"agents": {"agy": entry}}))
        self.assertEqual(check()["action"], "not_registered")
        entry["enabled"] = True
        self.local.write_text(json.dumps({"agents": {"agy": entry}}))
        self.assertEqual(check()["routes"][msg["id"]], "wait")
        router = gate.MailRouter(self.store)
        router.register_session(agent="agy", session_id="desk", owned_threads=[msg["thread_id"]])
        entry["unmatched_policy"] = "spawn"
        self.local.write_text(json.dumps({"agents": {"agy": entry}}))
        self.assertEqual(check()["routes"][msg["id"]], "offered")
        self.assertEqual(check()["routes"][msg["id"]], "offer_pending")
        offers = router.list_offers(session_id="desk")
        self.assertEqual(len(offers), 1)
        router.accept_offer(offers[0]["offer_id"], session_id="desk")
        self.assertEqual(check()["routes"][msg["id"]], "already_accepted")
        other = self.store.send_message("cc", "agy#remote", "Review", "Please check", msg_type="question")
        self.assertEqual(check()["routes"][other["id"]], "wait")

    def test_single_desktop_dispatch_by_default(self):
        self.local.write_text('{"agents":{"agy":{"consumer":"agy-sidecar","unmatched_policy":"spawn"}}}')
        self.store.send_message("cc", "agy", "Review", "Please check", msg_type="question")
        calls = []
        def launch(prompt, **params):
            calls.append(params["agentapi_bin"])
            return {"ok": True}
        for ts in (1000, 2000, 3000):
            gate.run_gate(self.store, "agy", self.state_dir, launcher=launch, now_ts=ts,
                          notifier=lambda *args: True)
        self.assertEqual(calls, [str(Path.home() / ".gemini/antigravity/bin/agentapi")])

    def test_uncertain_result_held_and_no_second_consumer(self):
        self.store.send_message("cc", "agy", "Review", "Please check", msg_type="question")
        calls = []
        def timeout(prompt, **params):
            calls.append(prompt)
            return {"ok": False, "returncode": 124}
        initial = gate.run_gate(self.store, "agy", self.state_dir, launcher=timeout, now_ts=1000)
        self.assertEqual(initial["exit_code"], 124)
        gate.run_gate(self.store, "agy", self.state_dir, launcher=timeout, now_ts=2100,
                      notifier=lambda *args: True)
        other = gate.run_gate(self.store, "agy", self.root / "other", launcher=timeout)
        self.assertEqual(list(other["routes"].values()), ["already_spawned"])
        self.assertEqual(len(calls), 1)

    def test_is_autopilot_eligible_rules(self) -> None:
        # Eligible cases (unacked)
        self.assertTrue(
            gate.is_autopilot_eligible(
                {"is_acked": False, "needs_reply": True, "expects_reply": False, "type": "note", "from": "codex"}
            )
        )
        self.assertTrue(
            gate.is_autopilot_eligible(
                {"is_acked": False, "needs_reply": False, "expects_reply": True, "type": "note", "from": "codex"}
            )
        )
        for t in ("question", "review.request", "blocker", "handoff"):
            self.assertTrue(
                gate.is_autopilot_eligible(
                    {"is_acked": False, "needs_reply": False, "expects_reply": False, "type": t, "from": "codex"}
                ),
                msg=f"type={t} should be eligible",
            )
        self.assertTrue(
            gate.is_autopilot_eligible(
                {"is_acked": False, "needs_reply": False, "expects_reply": False, "type": "note", "from": "human"}
            )
        )

        # Non-eligible peer FYI notifications
        for t in ("note", "status", "decision", "review.result"):
            self.assertFalse(
                gate.is_autopilot_eligible(
                    {"is_acked": False, "needs_reply": False, "expects_reply": False, "type": t, "from": "codex"}
                ),
                msg=f"peer FYI type={t} should be ignored",
            )

        # Already acked must always be False
        self.assertFalse(
            gate.is_autopilot_eligible(
                {"is_acked": True, "needs_reply": True, "expects_reply": True, "type": "blocker", "from": "human"}
            )
        )

    def test_empty_inbox_and_peer_fyi_keep_gate_closed(self) -> None:
        launch_calls = []
        notify_calls = []

        def fake_launch(*args, **kwargs):
            launch_calls.append((args, kwargs))
            return {"ok": True, "returncode": 0}

        def fake_notify(*args):
            notify_calls.append(args)
            return True

        # 1) Empty inbox
        res_empty = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_000.0,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(res_empty["exit_code"], 0)
        self.assertEqual(res_empty["action"], "noop")
        self.assertEqual(res_empty["eligible_count"], 0)
        self.assertEqual(res_empty["due_count"], 0)
        self.assertEqual(launch_calls, [])
        self.assertEqual(notify_calls, [])
        self.assertFalse((self.state_dir / "dispatch_state.json").exists())

        # 2) Only ordinary peer FYI notifications (note/status/decision, expects_reply=False)
        self.store.send_message("codex", "agy", "FYI note", "just info", msg_type="note")
        self.store.send_message("cc", "agy", "Status update", "all green", msg_type="status")
        self.store.send_message("codex", "agy", "Decision logged", "picked A", msg_type="decision")

        res_fyi = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_010.0,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(res_fyi["exit_code"], 0)
        self.assertEqual(res_fyi["action"], "noop")
        self.assertEqual(res_fyi["eligible_count"], 0)
        self.assertEqual(res_fyi["due_count"], 0)
        self.assertEqual(launch_calls, [])
        self.assertEqual(notify_calls, [])

    def test_select_due_messages_sorting_batch_and_non_mutation(self) -> None:
        eligible = [
            {
                "id": "M_LOW_NR",
                "needs_reply": True,
                "priority": "low",
                "created_at": "2026-12-22T01:00:00.000Z",
            },
            {
                "id": "M_URGENT_HUMAN_NOTE",
                "needs_reply": False,
                "priority": "urgent",
                "created_at": "2026-12-22T00:00:00.000Z",
                "from": "human",
            },
            {
                "id": "M_HIGH_NEW",
                "needs_reply": True,
                "priority": "high",
                "created_at": "2026-12-22T02:00:00.000Z",
            },
            {
                "id": "M_HIGH_OLD",
                "needs_reply": True,
                "priority": "high",
                "created_at": "2026-12-22T01:30:00.000Z",
            },
            {
                "id": "M_URGENT_NR",
                "needs_reply": True,
                "priority": "urgent",
                "created_at": "2026-12-22T03:00:00.000Z",
            },
        ]
        orig_state = {
            "version": 1,
            "dispatched": {
                "M_CLOSED": {"attempts": 2, "last_dispatched_at": 100.0, "escalated": False}
            },
        }
        due, exhausted, cleaned = gate.select_due_messages(
            eligible,
            orig_state,
            now_ts=2000.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            max_batch=4,
        )
        self.assertEqual(
            [m["id"] for m in due],
            ["M_URGENT_NR", "M_HIGH_OLD", "M_HIGH_NEW", "M_LOW_NR"],
        )
        self.assertEqual(exhausted, [])
        self.assertNotIn("M_CLOSED", cleaned["dispatched"])
        # Original state dict was not mutated
        self.assertIn("M_CLOSED", orig_state["dispatched"])

    def test_first_dispatch_cooldown_retry_exhaustion_escalation_and_cleanup(self) -> None:
        msg = self.store.send_message(
            "codex",
            "agy",
            "Review patch",
            "Please verify the new autopilot gate logic.",
            msg_type="review.request",
            priority="high",
        )
        msg_before = self._snapshot_tree(self.store.messages_dir)
        cur_before = self._snapshot_tree(self.store.cursors_dir)

        launched_prompts = []
        notifications = []

        def fake_launch(prompt: str, **kwargs):
            launched_prompts.append((prompt, kwargs))
            return {"ok": True, "returncode": 0, "cmd": ["agentapi", "new-conversation", "--", "<prompt>"]}

        def fake_notify(title: str, subtitle: str, body: str) -> bool:
            notifications.append((title, subtitle, body))
            return True

        t0 = 1_700_000_000.0
        state_path = self.state_dir / "dispatch_state.json"

        # 1) First arrival -> gate opens, dispatches, writes dispatch_state.json (attempts=1)
        r1 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0,
            cooldown_seconds=900.0,
            max_attempts=3,
            model="gemini-pro",
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r1["exit_code"], 0)
        self.assertEqual(r1["action"], "dispatch")
        self.assertEqual(r1["due_ids"], [msg["id"]])
        self.assertEqual(len(launched_prompts), 1)
        self.assertEqual(launched_prompts[0][1]["model"], "gemini-pro")
        prompt1 = launched_prompts[0][0]
        self.assertIn(msg["id"], prompt1)
        self.assertIn(msg["thread_id"], prompt1)
        self.assertIn("Review patch", prompt1)
        self.assertIn("重试次数=0", prompt1)
        self.assertNotIn("上次自动唤醒未闭环", prompt1)
        self.assertIn("amail thread <tid> --as agy", prompt1)
        self.assertIn(
            "amail reply <id> --from agy --type <status|review.result> --body-file -",
            prompt1,
        )
        self.assertIn("git push", prompt1)
        self.assertIn(str(Path.home() / ".local/bin/amail"), prompt1)
        self.assertEqual(notifications, [])
        self.assertTrue(state_path.exists())
        self.assertEqual(list(self.state_dir.glob("*.tmp")), [])
        st1 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(st1["dispatched"][msg["id"]]["attempts"], 1)
        self.assertFalse(st1["dispatched"][msg["id"]]["escalated"])

        # Mailbox messages/ and cursors/ strictly untouched
        self.assertEqual(self._snapshot_tree(self.store.messages_dir), msg_before)
        self.assertEqual(self._snapshot_tree(self.store.cursors_dir), cur_before)

        # 2) Within cooldown (< 900s) -> skipped, no relaunch
        r2 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0 + 600.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r2["exit_code"], 0)
        self.assertEqual(r2["action"], "noop")
        self.assertEqual(len(launched_prompts), 1)
        self.assertEqual(notifications, [])

        # 3) Past cooldown (>= 900s), still unclosed -> retry #1 (attempts 1 -> 2), prompt includes retry warning
        r3 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0 + 900.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r3["exit_code"], 0)
        self.assertEqual(r3["action"], "dispatch")
        self.assertEqual(len(launched_prompts), 2)
        self.assertIn("重试次数=1", launched_prompts[1][0])
        self.assertIn("上次自动唤醒未闭环，请核查线程后补齐回复", launched_prompts[1][0])
        st3 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(st3["dispatched"][msg["id"]]["attempts"], 2)

        # 4) Past cooldown again -> retry #2 (attempts 2 -> 3, hits max_attempts)
        r4 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0 + 1800.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r4["exit_code"], 0)
        self.assertEqual(r4["action"], "dispatch")
        self.assertEqual(len(launched_prompts), 3)
        self.assertIn("重试次数=2", launched_prompts[2][0])
        self.assertEqual(notifications, [])
        st4 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(st4["dispatched"][msg["id"]]["attempts"], 3)
        self.assertFalse(st4["dispatched"][msg["id"]]["escalated"])

        # 5) Past cooldown after max_attempts -> stop relaunching, send ONE macOS escalation alert
        r5 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0 + 2700.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r5["exit_code"], 0)
        self.assertEqual(r5["action"], "escalate")
        self.assertEqual(r5["due_count"], 0)
        self.assertEqual(r5["exhausted_ids"], [msg["id"]])
        self.assertEqual(len(launched_prompts), 3)  # no more launches
        self.assertEqual(len(notifications), 1)
        self.assertTrue(r5["escalation"]["sent"])
        self.assertIn("自动唤醒已达上限", notifications[0][0])
        self.assertIn(msg["id"][:12], notifications[0][1])
        st5 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertTrue(st5["dispatched"][msg["id"]]["escalated"])

        # 6) Subsequent cycles after escalation -> silent, no duplicate alert, no relaunch
        r6 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0 + 5000.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r6["exit_code"], 0)
        self.assertEqual(r6["action"], "noop")
        self.assertEqual(len(launched_prompts), 3)
        self.assertEqual(len(notifications), 1)

        # 7) Reply and ack closes the message -> automatically pruned from dispatch_state.json
        self.store.send_message(
            "agy",
            "codex",
            "",
            "Reviewed and verified.",
            msg_type="review.result",
            reply_to=msg["id"],
            ack_reply_to=True,
        )
        r7 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0 + 5100.0,
            cooldown_seconds=900.0,
            max_attempts=3,
            launcher=fake_launch,
            notifier=fake_notify,
        )
        self.assertEqual(r7["exit_code"], 0)
        self.assertEqual(r7["action"], "noop")
        self.assertEqual(r7["pruned_ids"], [msg["id"]])
        st7 = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(st7["dispatched"], {})

    def test_agentapi_argv_order_and_failure_does_not_increment_attempts(self) -> None:
        msg = self.store.send_message(
            "codex", "agy", "Urgent question", "Need confirmation", msg_type="question", priority="urgent"
        )

        # 1) Verify launch_agentapi exact argv order with and without --model
        ok_bin, ok_log = self._make_fake_agentapi("direct_ok", exit_code=0)
        res_no_model = gate.launch_agentapi("hello prompt", agentapi_bin=str(ok_bin), model="")
        self.assertTrue(res_no_model["ok"])
        self.assertEqual(res_no_model["returncode"], 0)

        res_with_model = gate.launch_agentapi(
            "second prompt", agentapi_bin=str(ok_bin), model="gemini-2.5-pro"
        )
        self.assertTrue(res_with_model["ok"])
        recorded = json.loads(ok_log.read_text(encoding="utf-8"))
        self.assertEqual(recorded[0], ["new-conversation", "--", "hello prompt"])
        self.assertEqual(
            recorded[1],
            ["new-conversation", "--model=gemini-2.5-pro", "--", "second prompt"],
        )

        # 2) Failing fake agentapi via CLI -> non-zero exit code, attempts NOT recorded as dispatched
        fail_bin, fail_log = self._make_fake_agentapi("cli_fail", exit_code=42)
        proc_fail = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--agent",
                "agy",
                "--state-dir",
                str(self.state_dir),
                "--model",
                "test-model",
                "--agentapi-bin",
                str(fail_bin),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_fail.returncode, 42)
        fail_data = json.loads(proc_fail.stdout)
        self.assertEqual(fail_data["action"], "dispatch_failed")
        self.assertFalse(fail_data["dispatched"]["ok"])
        self.assertEqual(fail_data["exit_code"], 42)
        # dispatch_state.json must NOT mark this message as attempted
        state_path = self.state_dir / "dispatch_state.json"
        if state_path.exists():
            st = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(msg["id"], st.get("dispatched", {}))
        # Verify CLI passed --model before -- and prompt
        fail_calls = json.loads(fail_log.read_text(encoding="utf-8"))
        self.assertEqual(len(fail_calls), 1)
        self.assertEqual(fail_calls[0][:3], ["new-conversation", "--model=test-model", "--"])
        self.assertIn(msg["id"], fail_calls[0][3])

        # 3) Now run CLI with succeeding fake agentapi -> exit 0 and attempts=1 persisted
        ok_bin2, ok_log2 = self._make_fake_agentapi("cli_ok", exit_code=0)
        proc_ok = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--agent",
                "agy",
                "--state-dir",
                str(self.state_dir),
                "--model",
                "test-model",
                "--agentapi-bin",
                str(ok_bin2),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
        ok_data = json.loads(proc_ok.stdout)
        self.assertEqual(ok_data["action"], "dispatch")
        self.assertTrue(ok_data["dispatched"]["ok"])
        self.assertTrue(state_path.exists())
        st_ok = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(st_ok["dispatched"][msg["id"]]["attempts"], 1)
        ok_calls2 = json.loads(ok_log2.read_text(encoding="utf-8"))
        self.assertEqual(len(ok_calls2), 1)
        self.assertEqual(ok_calls2[0][:3], ["new-conversation", "--model=test-model", "--"])

    def test_send_macos_notification_uses_safe_argv_only(self) -> None:
        evil_subject = '"; do shell script "rm -rf /" -- \'injected\''
        with patch.object(gate.sys, "platform", "darwin"), patch.object(
            gate.os.path, "exists", return_value=True
        ), patch.object(gate.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            ok = gate.send_macos_notification(
                "Agent Mail (agy) 自动唤醒已达上限",
                "[question] codex · 01TEST",
                evil_subject,
            )
            self.assertTrue(ok)
            mock_run.assert_called_once()
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[0], "/usr/bin/osascript")
            self.assertEqual(cmd[1], "-e")
            self.assertEqual(cmd[2], gate.APPLESCRIPT_NOTIFY)
            self.assertNotIn("do shell script", cmd[2])
            self.assertEqual(cmd[3], "--")
            self.assertEqual(cmd[6], evil_subject)

    def test_cli_dry_run_json_and_isolated_symlink_execution(self) -> None:
        msg = self.store.send_message(
            "human", "agy", "Check status", "Please check", msg_type="note"
        )
        symlink_dir = self.root / "symlink_bin"
        symlink_dir.mkdir(parents=True, exist_ok=True)
        symlink_path = symlink_dir / "agy_autopilot_gate.py"
        symlink_path.symlink_to(GATE_SCRIPT)

        # Ensure script is executable
        self.assertTrue(os.access(GATE_SCRIPT, os.X_OK))

        # Pass a deliberately invalid agentapi binary to prove --dry-run never invokes it
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(symlink_path),
                "--home",
                str(self.home),
                "--agent",
                "agy",
                "--state-dir",
                str(self.state_dir),
                "--model",
                "dry-model",
                "--agentapi-bin",
                "/nonexistent/agentapi",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["action"], "dispatch")
        self.assertEqual(data["eligible_count"], 1)
        self.assertEqual(data["due_ids"], [msg["id"]])
        self.assertTrue(data["dispatched"]["dry_run"])
        self.assertEqual(data["dispatched"]["model"], "dry-model")
        self.assertIn(msg["id"], data["dispatched"]["prompt"])
        # --dry-run must NOT create dispatch_state.json
        self.assertFalse((self.state_dir / "dispatch_state.json").exists())

    def _write_sessions_json(
        self,
        router_id: str = "conv-router",
        sessions: dict | None = None,
    ) -> Path:
        path = self.state_dir / "sessions.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if sessions is None:
            sessions = {
                "conv-amail": {"project": "AgentMail", "keywords": ["agent-mail", "amail"]},
                "conv-dte": {"project": "DTE", "keywords": ["dte", "wavedrom"]},
            }
        payload: dict = {"sessions": sessions}
        if router_id:
            payload["router"] = router_id
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def test_choose_agy_session_priority_and_ambiguity(self) -> None:
        sessions_path = self._write_sessions_json()
        cfg = gate.load_sessions_config(sessions_path)
        bindings = {
            "T_BOUND": {"session_id": "conv-dte", "updated_at": "2026-12-24T00:00:00Z", "source": "auto"},
        }
        live = [
            {
                "session_id": "conv-amail",
                "owned_threads": ["T_LIVE"],
                "owned_plans": ["P_LIVE"],
            }
        ]

        # 1) Explicit agy#<cid> beats thread_binding, live router, project, keyword
        c1 = gate.choose_agy_session(
            {
                "id": "M1",
                "thread_id": "T_BOUND",
                "to": ["agy#conv-amail"],
                "repo": "DTE",
                "subject": "dte wavedrom",
            },
            cfg,
            bindings,
            live_sessions=live,
        )
        self.assertEqual(c1["session_id"], "conv-amail")
        self.assertEqual(c1["role"], "worker")
        self.assertEqual(c1["reason"], "explicit")

        # 1b) Explicit target_session in allowlist
        c1b = gate.choose_agy_session(
            {"id": "M1B", "thread_id": "T_NEW", "to": ["agy"], "target_session": "conv-dte"},
            cfg,
            bindings,
            live_sessions=live,
        )
        self.assertEqual(c1b["session_id"], "conv-dte")
        self.assertEqual(c1b["reason"], "explicit")

        # 2) thread_bindings beats live router / project / keyword
        c2 = gate.choose_agy_session(
            {"id": "M2", "thread_id": "T_BOUND", "to": ["agy"], "repo": "AgentMail", "subject": "amail"},
            cfg,
            bindings,
            live_sessions=live,
        )
        self.assertEqual(c2["session_id"], "conv-dte")
        self.assertEqual(c2["reason"], "thread_binding")

        # 3) Live MailRouter owned_threads / owned_plans beats project / keyword
        c3a = gate.choose_agy_session(
            {"id": "M3A", "thread_id": "T_LIVE", "to": ["agy"], "repo": "DTE"},
            cfg,
            bindings,
            live_sessions=live,
        )
        self.assertEqual(c3a["session_id"], "conv-amail")
        self.assertEqual(c3a["reason"], "live_router_thread")

        c3b = gate.choose_agy_session(
            {"id": "M3B", "thread_id": "T_OTHER", "plan_id": "P_LIVE", "to": ["agy"], "repo": "DTE"},
            cfg,
            bindings,
            live_sessions=live,
        )
        self.assertEqual(c3b["session_id"], "conv-amail")
        self.assertEqual(c3b["reason"], "live_router_plan")

        # 4a) Unique project (msg.repo) match
        c4a = gate.choose_agy_session(
            {"id": "M4A", "thread_id": "T4A", "to": ["agy"], "repo": "/Users/marinus/Lab/AgyProjects/AgentMail"},
            cfg,
            {},
        )
        self.assertEqual(c4a["session_id"], "conv-amail")
        self.assertEqual(c4a["reason"], "project_match")

        # 4b) Unique keywords match
        c4b = gate.choose_agy_session(
            {"id": "M4B", "thread_id": "T4B", "to": ["agy"], "subject": "Fix wavedrom diagram"},
            cfg,
            {},
        )
        self.assertEqual(c4b["session_id"], "conv-dte")
        self.assertEqual(c4b["reason"], "keyword_match")

        # 5a) Ambiguous keywords match -> falls back to router
        c5a = gate.choose_agy_session(
            {"id": "M5A", "thread_id": "T5A", "to": ["agy"], "subject": "amail and dte overlap"},
            cfg,
            {},
        )
        self.assertEqual(c5a["session_id"], "conv-router")
        self.assertEqual(c5a["role"], "router")
        self.assertEqual(c5a["reason"], "ambiguous-or-unmatched")

        # 5b) Unmatched -> falls back to router
        c5b = gate.choose_agy_session(
            {"id": "M5B", "thread_id": "T5B", "to": ["agy"], "subject": "random topic"},
            cfg,
            {},
        )
        self.assertEqual(c5b["session_id"], "conv-router")
        self.assertEqual(c5b["role"], "router")

        # 6) No router and no match -> returns None (legacy spawn fallback)
        no_router_cfg = gate.load_sessions_config(self._write_sessions_json(router_id=""))
        self.assertIsNone(
            gate.choose_agy_session(
                {"id": "M6", "thread_id": "T6", "to": ["agy"], "subject": "unmatched"},
                no_router_cfg,
                {},
            )
        )

    def test_get_conversation_state_preflight_variants(self) -> None:
        # Unset env (and hub discovery disabled) -> unconfigured without crashing
        with patch.dict(os.environ, {}, clear=True):
            res = gate.get_conversation_state("conv-1", discover_hubs=False)
            self.assertEqual(res["status"], "unconfigured")

        class _FakeResp:
            def __init__(self, body: dict):
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # Idle
        with patch.object(
            gate.urllib.request,
            "urlopen",
            return_value=_FakeResp({"annotations": {"archived": False}, "state": {"runState": "RUN_STATE_IDLE"}}),
        ) as mock_open:
            res_idle = gate.get_conversation_state("conv-1", ls_address="127.0.0.1:9999", csrf_token="tok")
            self.assertEqual(res_idle["status"], "idle")
            req = mock_open.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:9999/product.v1.ConversationService/GetConversation")
            self.assertEqual(req.get_header("Connect-protocol-version"), "1")
            self.assertEqual(req.get_header("X-antigravity-csrf-token"), "tok")

        # Busy (running / cancelling)
        for rs in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
            with patch.object(
                gate.urllib.request,
                "urlopen",
                return_value=_FakeResp({"annotations": {"archived": False}, "state": {"runState": rs}}),
            ):
                self.assertEqual(
                    gate.get_conversation_state("conv-1", ls_address="127.0.0.1:9999", csrf_token="tok")["status"],
                    "busy",
                )

        # Archived
        with patch.object(
            gate.urllib.request,
            "urlopen",
            return_value=_FakeResp({"annotations": {"archived": True}, "state": {"runState": "RUN_STATE_IDLE"}}),
        ):
            self.assertEqual(
                gate.get_conversation_state("conv-1", ls_address="127.0.0.1:9999", csrf_token="tok")["status"],
                "archived",
            )

        # HTTP 404 -> not_found
        err_404 = gate.urllib.error.HTTPError(
            "http://127.0.0.1:9999/product.v1.ConversationService/GetConversation",
            404,
            "Not Found",
            hdrs=None,
            fp=None,
        )
        with patch.object(gate.urllib.request, "urlopen", side_effect=err_404):
            self.assertEqual(
                gate.get_conversation_state("conv-404", ls_address="127.0.0.1:9999", csrf_token="tok")["status"],
                "not_found",
            )

    def test_session_inject_autobind_dedup_and_direct_non_reply_mail(self) -> None:
        self._write_sessions_json()
        ok_bin, ok_log = self._make_fake_agentapi("send_msg_ok", exit_code=0)

        # 1) Direct question matching AgentMail project -> idle worker -> send-message --as-user + auto-bind
        m1 = self.store.send_message(
            "codex", "agy", "AgentMail upgrade", "Please check", msg_type="question", repo="AgentMail"
        )
        res1 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_000.0,
            model="pro",
            agentapi_bin=str(ok_bin),
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
            launcher=lambda *a, **kw: self.fail("should not spawn new-conversation"),
        )
        self.assertEqual(res1["action"], "dispatch")
        self.assertEqual(len(res1["session_dispatches"]), 1)
        self.assertEqual(res1["session_dispatches"][0]["conv_id"], "conv-amail")
        self.assertEqual(res1["session_dispatches"][0]["role"], "worker")

        # Verify exact send-message argv (--title omitted when --as-user is set)
        calls = json.loads(ok_log.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "send-message")
        self.assertFalse(any(arg.startswith("--title=") for arg in calls[0]))
        self.assertEqual(calls[0][1], "--as-user")
        self.assertEqual(calls[0][2], "--model=pro")
        self.assertEqual(calls[0][3], "conv-amail")
        self.assertIn(f"read {m1['id']} --as agy", calls[0][4])
        self.assertIn("纯通知、回执不回复", calls[0][4])
        self.assertIn("不自动 ACK", calls[0][4])
        self.assertNotIn("--ack", calls[0][4])
        self.assertNotIn("AgentMail upgrade", calls[0][4])
        self.assertNotIn("Please check", calls[0][4])

        # Verify Desktop core auto-persisted the thread binding
        core = Desktop(self.store, "agy")
        d_bindings = {b["tid"]: b for b in core.status()["bindings"]}
        self.assertIn(m1["thread_id"], d_bindings)
        self.assertEqual(d_bindings[m1["thread_id"]]["sid"], "conv-amail")
        self.assertEqual(d_bindings[m1["thread_id"]]["source"], "delivery")

        # 2) Same msg_id must NEVER be delivered twice to the worker even past cooldown with allow_redispatch=True
        res2 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_005_000.0,
            agentapi_bin=str(ok_bin),
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(res2["action"], "noop")
        self.assertEqual(len(json.loads(ok_log.read_text(encoding="utf-8"))), 1)

        # 3) Under Desktop core, non-urgent status/note with expects_reply=False is suppressed,
        #    while review.result / urgent status on the bound thread IS delivered to the bound worker.
        self.store.send_message(
            "codex",
            "agy",
            "",
            "Routine status FYI on bound thread",
            msg_type="status",
            reply_to=m1["id"],
            expects_reply=False,
        )
        m2 = self.store.send_message(
            "codex",
            "agy",
            "",
            "Review result on bound thread",
            msg_type="review.result",
            reply_to=m1["id"],
            expects_reply=False,
        )
        # Also send broadcast and CC-only FYI mail on the same thread -> must be skipped!
        self.store.send_message(
            "codex", "all", "Broadcast FYI", "ignore", msg_type="note", thread_id=m1["thread_id"]
        )
        self.store.send_message(
            "codex", "cc", "CC-only FYI", "ignore", msg_type="status", cc=["agy#conv-amail"], thread_id=m1["thread_id"]
        )
        res3 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_006_000.0,
            agentapi_bin=str(ok_bin),
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(res3["action"], "dispatch")
        self.assertEqual([d["msg_id"] for d in res3["session_dispatches"]], [m2["id"]])
        self.assertEqual(res3["session_dispatches"][0]["conv_id"], "conv-amail")

    def test_preflight_busy_defers_and_archived_or_404_falls_back_to_router(self) -> None:
        self._write_sessions_json()
        m_explicit = self.store.send_message(
            "codex", "agy#conv-amail", "Explicit worker msg", "body explicit", msg_type="question"
        )
        m_bound = self.store.send_message(
            "codex", "agy", "AgentMail context msg", "body context", msg_type="question", repo="AgentMail"
        )

        sent_calls = []

        def fake_send(conv_id, prompt, **kwargs):
            sent_calls.append((conv_id, prompt, kwargs))
            return {"ok": True, "returncode": 0}

        # 1) Worker is busy -> both messages deferred cleanly, zero sends, no spawn
        res_busy = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_000.0,
            sender=fake_send,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
            launcher=lambda *a, **kw: self.fail("must not spawn when busy"),
        )
        self.assertEqual(res_busy["action"], "deferred")
        self.assertEqual(len(res_busy["deferred"]), 2)
        self.assertEqual(sent_calls, [])

        # 2) Worker is archived/not_found -> unregisters dead worker in Desktop:
        #    - explicit agy#conv-amail (and previously busy-pinned deliveries) move to review/deferred
        #    - a fresh non-explicit context mail falls back to idle router with amail session delegate prompt
        m_fresh = self.store.send_message(
            "codex", "agy", "Fresh AgentMail context", "body fresh", msg_type="question", repo="AgentMail"
        )

        def state_archived_worker(cid: str) -> dict:
            if cid == "conv-amail":
                return {"status": "archived", "conv_id": cid}
            if cid == "conv-router":
                return {"status": "idle", "conv_id": cid}
            return {"status": "error", "conv_id": cid}

        res_fb = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_100.0,
            sender=fake_send,
            state_checker=state_archived_worker,
        )
        self.assertEqual(res_fb["action"], "dispatch")
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][0], "conv-router")
        router_prompt = sent_calls[0][1]
        self.assertIn("总台分流与处理", router_prompt)
        self.assertIn("不要硬凑给不相关会话", router_prompt)
        self.assertIn(f"amail session delegate --as agy --message {m_fresh['id']} --to <session_id>", router_prompt)
        self.assertIn("conv-dte", router_prompt)
        # Explicit target was deferred, never silently redirected
        self.assertTrue(
            any(d["msg_id"] == m_explicit["id"] and d["reason"] == "worker_archived" for d in res_fb["deferred"])
        )
        # Dead worker was tombstoned in Desktop; previously busy-pinned m_bound moved to review/revoked
        core = Desktop(self.store, "agy")
        self.assertNotIn("conv-amail", core.sessions())
        self.assertEqual(core.delivery(m_bound["id"])["state"], "review")

        # 3) Router itself is busy -> deferred cleanly
        m3 = self.store.send_message(
            "codex", "agy", "Unmatched topic", "who owns this?", msg_type="question"
        )
        res_rbusy = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            now_ts=1_700_000_200.0,
            sender=fake_send,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
        )
        self.assertEqual(res_rbusy["action"], "deferred")
        self.assertTrue(any(d["msg_id"] == m3["id"] for d in res_rbusy["deferred"]))

    def test_cli_bind_unbind_and_router_status(self) -> None:
        sessions_path = self._write_sessions_json()

        # --bind-thread + --bind-session
        p_bind = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--state-dir",
                str(self.state_dir),
                "--bind-thread",
                "01THREADABC",
                "--bind-session",
                "conv-amail",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_bind.returncode, 0, msg=p_bind.stderr)
        bind_out = json.loads(p_bind.stdout)
        self.assertEqual(bind_out["thread_id"], "01THREADABC")
        self.assertEqual(bind_out["session_id"], "conv-amail")
        self.assertEqual(bind_out["source"], "manual")

        # --router-status
        p_status = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--state-dir",
                str(self.state_dir),
                "--sessions-file",
                str(sessions_path),
                "--router-status",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_status.returncode, 0, msg=p_status.stderr)
        status_out = json.loads(p_status.stdout)
        self.assertTrue(status_out["sessions_configured"])
        self.assertEqual(status_out["router"], "conv-router")
        self.assertIn("01THREADABC", status_out["thread_bindings"])

        # --unbind-thread
        p_unbind = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--state-dir",
                str(self.state_dir),
                "--unbind-thread",
                "01THREADABC",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_unbind.returncode, 0, msg=p_unbind.stderr)
        unbind_out = json.loads(p_unbind.stdout)
        self.assertTrue(unbind_out["unbound"])
        self.assertEqual(gate.load_thread_bindings(self.state_dir / "thread_bindings.json"), {})

    def test_cli_no_as_user_flag_and_default_as_user(self):
        sessions_path = self.state_dir / "sessions.json"
        sessions_path.parent.mkdir(parents=True, exist_ok=True)
        sessions_path.write_text(
            json.dumps(
                {
                    "router": "conv-router",
                    "sessions": {"conv-router": {"project": "inbox", "keywords": []}},
                }
            ),
            encoding="utf-8",
        )
        self.store.send_message(
            "codex", "agy", "Triage check", "Body", msg_type="question", expects_reply=True
        )
        fake_bin, log_path = self._make_fake_agentapi("no_as_user")
        env = dict(os.environ)
        env["HOME"] = str(self.home.parent)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)
        env.pop("ANTIGRAVITY_CSRF_TOKEN", None)

        # Default dry-run uses as_user=True
        p_dry = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--state-dir",
                str(self.state_dir),
                "--agentapi-bin",
                str(fake_bin),
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p_dry.returncode, 0, msg=p_dry.stderr)
        dry_out = json.loads(p_dry.stdout)
        self.assertTrue(dry_out["session_dispatches"][0]["as_user"])

        # --no-as-user omits --as-user from agentapi send-message argv
        p_live = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(GATE_SCRIPT),
                "--home",
                str(self.home),
                "--state-dir",
                str(self.state_dir),
                "--agentapi-bin",
                str(fake_bin),
                "--no-as-user",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p_live.returncode, 0, msg=p_live.stderr)
        calls = json.loads(log_path.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "send-message")
        self.assertNotIn("--as-user", calls[0])

    def test_send_agentapi_message_omits_title_when_as_user(self) -> None:
        fake_bin, log_path = self._make_fake_agentapi("title_vs_as_user", exit_code=0)

        res_as_user = gate.send_agentapi_message(
            "conv-1",
            "hello as user",
            title="AgentMail: test subject",
            as_user=True,
            agentapi_bin=str(fake_bin),
        )
        self.assertTrue(res_as_user["ok"])

        res_no_as_user = gate.send_agentapi_message(
            "conv-2",
            "hello not as user",
            title="AgentMail: test subject",
            as_user=False,
            agentapi_bin=str(fake_bin),
        )
        self.assertTrue(res_no_as_user["ok"])

        calls = json.loads(log_path.read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)

        # as_user=True -> --as-user present, NO --title= arg
        self.assertIn("--as-user", calls[0])
        self.assertFalse(any(arg.startswith("--title=") for arg in calls[0]))
        self.assertEqual(calls[0], ["send-message", "--as-user", "conv-1", "hello as user"])

        # as_user=False -> --title=... present, NO --as-user arg
        self.assertIn("--title=AgentMail: test subject", calls[1])
        self.assertNotIn("--as-user", calls[1])
        self.assertEqual(
            calls[1],
            ["send-message", "--title=AgentMail: test subject", "conv-2", "hello not as user"],
        )

    def test_desktop_core_lifecycle_ready_handled_delegation_and_outcomes(self) -> None:
        ws_router = self.root / "ws_router"
        ws_worker = self.root / "ws_worker"
        ws_router.mkdir()
        ws_worker.mkdir()
        core = Desktop(self.store, "agy")
        core.register("conv-hub", ws_router, repo="inbox", role="router")
        core.register("conv-w1", ws_worker, repo="AgentMail", keywords=["amail"], role="worker")

        # 1) Unmatched mail -> triaged by hub -> delegated to worker -> delivered to worker on next pass
        m_triage = self.store.send_message(
            "codex", "agy", "Ambiguous request", "where does this go?", msg_type="question"
        )
        sent: list[tuple[str, str]] = []

        def fake_send(conv_id, prompt, **kwargs):
            sent.append((conv_id, prompt))
            return {"ok": True, "returncode": 0}

        r1 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            sender=fake_send,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(r1["action"], "dispatch")
        self.assertEqual(sent[-1][0], "conv-hub")
        self.assertIn(f"amail session delegate --as agy --message {m_triage['id']} --to <session_id>", sent[-1][1])
        self.assertEqual(core.delivery(m_triage["id"])["state"], "triaged")

        # Hub delegates to worker conv-w1
        core.delegate(m_triage["id"], "conv-w1", "conv-hub")
        self.assertEqual(core.delivery(m_triage["id"])["state"], "delegated")

        r2 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            sender=fake_send,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(r2["action"], "dispatch")
        self.assertEqual(sent[-1][0], "conv-w1")
        self.assertEqual(core.delivery(m_triage["id"])["state"], "delivered")

        # 2) Pre-send definite failure (rc=127) -> state='busy' (retryable); uncertain failure (rc=124) -> state='review'
        m_retry = self.store.send_message(
            "codex", "agy", "amail retry test", "body", msg_type="question"
        )
        r_busy = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            sender=lambda *a, **kw: {"ok": False, "returncode": 127, "error": "missing binary"},
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(r_busy["action"], "dispatch_failed")
        self.assertEqual(core.delivery(m_retry["id"])["state"], "busy")

        # Next pass retries the 'busy' delivery and hits timeout (124) -> moves to 'review'
        r_rev = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            sender=lambda *a, **kw: {"ok": False, "returncode": 124, "error": "timeout"},
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(r_rev["action"], "dispatch_failed")
        self.assertEqual(core.delivery(m_retry["id"])["state"], "review")

        # 3) ready() returns False (e.g. acked right before injection) -> finish("handled") and skip send
        m_race = self.store.send_message(
            "codex", "agy", "amail race test", "body", msg_type="question"
        )
        orig_ready = Desktop.ready

        def ack_then_ready(self_core, mid, sid):
            if mid == m_race["id"]:
                self.store.mark_messages("agy", [mid], ack=True, force=True, reason="handled")
            return orig_ready(self_core, mid, sid)

        sent_before = len(sent)
        with patch.object(Desktop, "ready", ack_then_ready):
            r_race = gate.run_gate(
                self.store,
                "agy",
                self.state_dir,
                sender=fake_send,
                state_checker=lambda cid: {"status": "idle", "conv_id": cid},
            )
        self.assertEqual(len(sent), sent_before)
        self.assertEqual(core.delivery(m_race["id"])["state"], "handled")
        self.assertEqual(r_race["action"], "noop")

    def test_dry_run_never_creates_or_mutates_desktop_db(self) -> None:
        self._write_sessions_json()
        self.store.send_message(
            "codex", "agy", "AgentMail dry check", "body", msg_type="question", repo="AgentMail"
        )
        db_path = self.store.tmp_dir / "desktop" / "desktop.sqlite3"
        self.assertFalse(db_path.exists())

        res = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            dry_run=True,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(res["action"], "dispatch")
        self.assertTrue(res["dry_run"])
        self.assertFalse(db_path.exists())

        # Now initialize Desktop DB and verify dry_run still creates zero delivery rows
        ws_w = self.root / "ws_dry"
        ws_w.mkdir()
        core = Desktop(self.store, "agy")
        core.register("conv-amail", ws_w, repo="AgentMail", role="worker")
        res2 = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            dry_run=True,
            state_checker=lambda cid: {"status": "idle", "conv_id": cid},
        )
        self.assertEqual(res2["action"], "dispatch")
        self.assertEqual(core.status()["deliveries"], [])

    def test_verify_desktop_fail_closed_and_workspace_checks(self) -> None:
        ws = self.root / "My Workspace"
        sub = ws / "nested"
        other_ws = self.root / "OtherWorkspace"
        sub.mkdir(parents=True)
        other_ws.mkdir(parents=True)
        ws_uri = "file://" + gate.urllib.parse.quote(str(ws.resolve()))

        base_env = {
            "ANTIGRAVITY_CONVERSATION_ID": "conv-self",
            "ANTIGRAVITY_LS_ADDRESS": "localhost:54321",
            "ANTIGRAVITY_CSRF_TOKEN": "tok",
            "ANTIGRAVITY_PROJECT_ID": "proj-123",
        }
        meta_with_ws = {
            "response": {
                "conversationMetadata": {
                    "metadata": {
                        "workspaces": [{"workspaceFolderAbsoluteUri": ws_uri}],
                        "projectId": "proj-123",
                    }
                }
            }
        }
        meta_no_ws = {
            "response": {
                "conversationMetadata": {
                    "metadata": {
                        "workspaces": [],
                        "projectId": "proj-123",
                    }
                }
            }
        }

        # Exact workspace match + idle/busy -> True
        for st in ("idle", "busy"):
            self.assertTrue(
                gate.verify_desktop(
                    "conv-self",
                    str(ws),
                    env=base_env,
                    state_checker=lambda cid, s=st: {"status": s},
                    metadata_loader=lambda cid: meta_with_ws,
                )
            )

        # Subdirectory inside workspace -> True
        self.assertTrue(
            gate.verify_desktop(
                "conv-self",
                str(sub),
                env=base_env,
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_with_ws,
            )
        )

        # Parent directory of workspace -> False (must not broaden ownership)
        self.assertFalse(
            gate.verify_desktop(
                "conv-self",
                str(self.root),
                env=base_env,
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_with_ws,
            )
        )

        # Mismatched workspace -> False (even if projectId matches!)
        self.assertFalse(
            gate.verify_desktop(
                "conv-self",
                str(other_ws),
                env=base_env,
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_with_ws,
            )
        )

        # Mismatched or missing ANTIGRAVITY_CONVERSATION_ID -> False
        self.assertFalse(
            gate.verify_desktop(
                "conv-other",
                str(ws),
                env=base_env,
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_with_ws,
            )
        )
        self.assertFalse(
            gate.verify_desktop(
                "conv-self",
                str(ws),
                env={},
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_with_ws,
            )
        )

        # Non-active conversation states -> False
        for bad_st in ("archived", "not_found", "unconfigured", "error"):
            self.assertFalse(
                gate.verify_desktop(
                    "conv-self",
                    str(ws),
                    env=base_env,
                    state_checker=lambda cid, s=bad_st: {"status": s},
                    metadata_loader=lambda cid: meta_with_ws,
                )
            )

        # Empty workspaces -> falls back to ANTIGRAVITY_PROJECT_ID == metadata.projectId
        self.assertTrue(
            gate.verify_desktop(
                "conv-self",
                str(other_ws),
                env=base_env,
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_no_ws,
            )
        )
        self.assertFalse(
            gate.verify_desktop(
                "conv-self",
                str(other_ws),
                env={**base_env, "ANTIGRAVITY_PROJECT_ID": "proj-wrong"},
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: meta_no_ws,
            )
        )

        # Missing metadata -> False
        self.assertFalse(
            gate.verify_desktop(
                "conv-self",
                str(ws),
                env=base_env,
                state_checker=lambda cid: {"status": "idle"},
                metadata_loader=lambda cid: None,
            )
        )

    def test_desktop_busy_preserves_target_and_revoked_or_open_error_never_spawns_legacy(self) -> None:
        ws_w = self.root / "ws_pin"
        ws_w.mkdir()
        core = Desktop(self.store, "agy")
        core.register("conv-w1", ws_w, repo="AgentMail", keywords=["amail"], role="worker")

        # 1) Busy preflight pins delivery state='busy' in Desktop (non-dry-run), preserving target
        m_busy = self.store.send_message(
            "codex", "agy", "amail busy pin", "body", msg_type="question"
        )
        res_busy_dry = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            dry_run=True,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
            launcher=lambda *a, **kw: self.fail("must not spawn"),
        )
        self.assertEqual(res_busy_dry["action"], "deferred")
        self.assertIsNone(core.delivery(m_busy["id"]))

        res_busy = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            dry_run=False,
            state_checker=lambda cid: {"status": "busy", "conv_id": cid},
            launcher=lambda *a, **kw: self.fail("must not spawn"),
        )
        self.assertEqual(res_busy["action"], "deferred")
        rec = core.delivery(m_busy["id"])
        self.assertIsNotNone(rec)
        self.assertEqual(rec["state"], "busy")
        self.assertEqual(rec["sid"], "conv-w1")

        # 2) Revoke all sessions -> desktop.sqlite3 still exists -> MUST NOT fall back to legacy spawn
        core.unregister("conv-w1")
        self.assertEqual(core.sessions(), {})
        self.store.send_message(
            "codex", "agy", "After all revoked", "body", msg_type="question"
        )
        res_revoked = gate.run_gate(
            self.store,
            "agy",
            self.state_dir,
            launcher=lambda *a, **kw: self.fail("must not fall back to legacy spawn when all sessions revoked"),
        )
        self.assertEqual(res_revoked["action"], "noop")
        self.assertEqual(res_revoked["exit_code"], 0)

        # 3) Desktop open failure when desktop is configured -> fail closed with desktop_error, never spawn
        with patch.object(gate, "_try_open_desktop", return_value=None):
            res_err = gate.run_gate(
                self.store,
                "agy",
                self.state_dir,
                launcher=lambda *a, **kw: self.fail("must not fall back to legacy spawn on desktop open error"),
            )
        self.assertEqual(res_err["action"], "desktop_error")
        self.assertEqual(res_err["exit_code"], 1)

    def test_build_router_prompt_forbids_forced_misdelegation(self) -> None:
        with patch.object(
            gate.local_reply_policy,
            "prompt_clause",
            return_value="本机审批底线：见 ~/.config/agent-mail/reply_policy.md（repo=demo-repo）",
        ) as mock_clause:
            prompt = gate.build_router_prompt(
                {
                    "id": "01MANKWA2GWJHW1ZS0FG7S7710",
                    "thread_id": "01MANKWA2GWJHW1ZS0FG7S7710",
                    "repo": "demo-repo",
                },
                {"router": "conv-router", "sessions": {}},
                "agy",
                self.store.home,
                desktop_sessions={
                    "conv-router": {"role": "router", "project": "inbox", "keywords": []},
                    "conv-w1": {"role": "worker", "project": "auto-chip", "keywords": ["auto-chip"]},
                },
            )
        mock_clause.assert_called_once_with(repo="demo-repo")
        self.assertIn("不要硬凑给不相关会话", prompt)
        self.assertIn("直接处理并用", prompt)
        self.assertIn("reply 01MANKWA2GWJHW1ZS0FG7S7710 --from agy --type status --body-file -", prompt)
        self.assertIn("session spawn --as agy --message 01MANKWA2GWJHW1ZS0FG7S7710 --project <project_id>", prompt)
        self.assertNotIn("agentapi new-conversation", prompt)
        self.assertIn("reply_policy.md", prompt)

    def test_build_router_prompt_includes_available_projects_and_spawn_command(self) -> None:
        msg_id = "01MANKWA2GWJHW1ZS0FG7S7710"
        prompt = gate.build_router_prompt(
            {"id": msg_id, "thread_id": msg_id},
            {"router": "conv-router", "sessions": {}},
            "agy",
            self.store.home,
            desktop_sessions={
                "conv-router": {"role": "router", "project": "inbox", "keywords": []},
                "conv-w1": {"role": "worker", "project": "auto-chip", "keywords": ["auto-chip"]},
            },
            available_projects=[
                {
                    "project_id": "e45a21a6-7766-4ea4-98da-716e8fcb98fe",
                    "project_name": "DE-代码",
                    "initiative_id": "de-code",
                },
                {
                    "project_id": "5b6dc52c-2f44-456d-a5f6-51c8fd7c00d7",
                    "project_name": "AgentMail",
                    "initiative_id": "agent-mail",
                },
            ],
        )
        self.assertIn("## 可新建会话的目标 Project 清单", prompt)
        self.assertIn("e45a21a6-7766-4ea4-98da-716e8fcb98fe | name=DE-代码 | initiative=de-code", prompt)
        self.assertIn("5b6dc52c-2f44-456d-a5f6-51c8fd7c00d7 | name=AgentMail | initiative=agent-mail", prompt)
        self.assertIn(
            f"amail session spawn --as agy --message {msg_id} --project <project_id>",
            prompt,
        )


if __name__ == "__main__":
    unittest.main()
