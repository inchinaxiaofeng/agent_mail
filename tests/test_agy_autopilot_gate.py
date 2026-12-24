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


if __name__ == "__main__":
    unittest.main()
