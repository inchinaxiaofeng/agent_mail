"""Tests for agy_watchdog.py (read-only SLA watchdog) and agy_mail_hook.py (Antigravity hooks)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_mail.models import parse_iso
from agent_mail.router import MailRouter
from agent_mail.store import MailStore

REPO_ROOT = Path(__file__).resolve().parents[1]
WATCHDOG_SCRIPT = REPO_ROOT / "skills" / "agent-mail" / "scripts" / "agy_watchdog.py"
HOOK_SCRIPT = REPO_ROOT / "skills" / "agent-mail" / "scripts" / "agy_mail_hook.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


watchdog = _load_module("agy_watchdog", WATCHDOG_SCRIPT)
mail_hook = _load_module("agy_mail_hook", HOOK_SCRIPT)


def _iso_offset(base_ts: float, delta_seconds: float) -> str:
    return watchdog._iso_from_ts(base_ts + delta_seconds)


class WatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "mail_home"
        self.state_dir = self.root / "watchdog_state"
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()

    def _snapshot_tree(self, folder: Path) -> dict:
        if not folder.exists():
            return {}
        snap = {}
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                snap[str(p.relative_to(folder))] = p.read_bytes()
        return snap

    def test_scan_pending_classifies_sorts_and_detects_stale_accepted_offers(self) -> None:
        m_low_note = self.store.send_message(
            "codex", "agy", "FYI low", "note body", msg_type="note", priority="low"
        )
        m_normal_q = self.store.send_message(
            "codex", "agy", "Normal question", "please check", msg_type="question", priority="normal"
        )
        m_high_note = self.store.send_message(
            "codex", "agy", "High FYI", "urgent fyi", msg_type="status", priority="high"
        )
        m_urgent_q = self.store.send_message(
            "codex", "agy", "Urgent blocker", "blocked now", msg_type="blocker", priority="urgent"
        )
        m_acked = self.store.send_message(
            "codex", "agy", "Already acked", "done", msg_type="note"
        )
        self.store.mark_messages("agy", [m_acked["id"]], read=True, ack=True)

        base_ts = parse_iso(m_urgent_q["created_at"]).timestamp()
        now_ts = base_ts + 2000.0

        # 1) Canonical MailRouter offer schema (agent, decided_at, target_session)
        offers_dir = self.home / "tmp" / "router" / "offers"
        offers_dir.mkdir(parents=True, exist_ok=True)
        (offers_dir / "offer-canonical.json").write_text(
            json.dumps(
                {
                    "offer_id": "OFFER1",
                    "msg_id": m_normal_q["id"],
                    "agent": "agy",
                    "target_session": "sess-main",
                    "status": "accepted",
                    "decided_at": _iso_offset(now_ts, -1000.0),
                }
            ),
            encoding="utf-8",
        )
        # 2) Simplified offer schema (agent_id, accepted_at, accepted_by)
        (offers_dir / "offer-simple.json").write_text(
            json.dumps(
                {
                    "offer_id": "OFFER2",
                    "msg_id": m_high_note["id"],
                    "agent_id": "agy",
                    "accepted_by": "sess-worker",
                    "status": "accepted",
                    "accepted_at": _iso_offset(now_ts, -950.0),
                }
            ),
            encoding="utf-8",
        )
        # 3) Fresh accepted offer (< 900s) must NOT be marked stale
        (offers_dir / "offer-fresh.json").write_text(
            json.dumps(
                {
                    "offer_id": "OFFER3",
                    "msg_id": m_urgent_q["id"],
                    "agent": "agy",
                    "target_session": "sess-fast",
                    "status": "accepted",
                    "decided_at": _iso_offset(now_ts, -300.0),
                }
            ),
            encoding="utf-8",
        )
        # 4) Different agent / non-accepted / corrupt JSON must be ignored
        (offers_dir / "offer-other.json").write_text(
            json.dumps(
                {
                    "offer_id": "OFFER4",
                    "msg_id": m_low_note["id"],
                    "agent": "codex",
                    "target_session": "sess-codex",
                    "status": "accepted",
                    "decided_at": _iso_offset(now_ts, -2000.0),
                }
            ),
            encoding="utf-8",
        )
        (offers_dir / "offer-corrupt.json").write_text("{broken", encoding="utf-8")

        items = watchdog.scan_pending(
            self.store, "agy", now_ts=now_ts, accepted_sla_seconds=900.0
        )
        ids = [it["id"] for it in items]
        self.assertEqual(
            ids,
            [m_urgent_q["id"], m_normal_q["id"], m_high_note["id"], m_low_note["id"]],
        )

        by_id = {it["id"]: it for it in items}
        self.assertEqual(by_id[m_urgent_q["id"]]["kind"], "needs_reply")
        self.assertFalse(by_id[m_urgent_q["id"]]["stale_accepted"])
        self.assertIsNone(by_id[m_urgent_q["id"]]["accepted_by"])

        self.assertEqual(by_id[m_normal_q["id"]]["kind"], "needs_reply")
        self.assertTrue(by_id[m_normal_q["id"]]["stale_accepted"])
        self.assertEqual(by_id[m_normal_q["id"]]["accepted_by"], "sess-main")

        self.assertEqual(by_id[m_high_note["id"]]["kind"], "unacked")
        self.assertTrue(by_id[m_high_note["id"]]["stale_accepted"])
        self.assertEqual(by_id[m_high_note["id"]]["accepted_by"], "sess-worker")

        self.assertEqual(by_id[m_low_note["id"]]["kind"], "unacked")
        self.assertFalse(by_id[m_low_note["id"]]["stale_accepted"])

    def test_scan_pending_integrates_with_real_mail_router_accept_offer(self) -> None:
        router = MailRouter(self.store)
        router.register_session(session_id="agy-s1", agent="agy", role="router")
        msg = self.store.send_message(
            "codex", "agy", "Router test", "needs answer", msg_type="question"
        )
        routed = router.route_message(msg, agent="agy")
        offer_id = routed["offer"]["offer_id"]
        accepted = router.accept_offer(offer_id, session_id="agy-s1")
        decided_ts = parse_iso(accepted["offer"]["decided_at"]).timestamp()

        not_stale = watchdog.scan_pending(
            self.store, "agy", now_ts=decided_ts + 300.0, accepted_sla_seconds=900.0
        )
        self.assertEqual(len(not_stale), 1)
        self.assertFalse(not_stale[0]["stale_accepted"])

        stale = watchdog.scan_pending(
            self.store, "agy", now_ts=decided_ts + 950.0, accepted_sla_seconds=900.0
        )
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0]["stale_accepted"])
        self.assertEqual(stale[0]["accepted_by"], "agy-s1")

    def test_compute_due_alerts_sla_immediate_repeat_max_stale_and_cleanup(self) -> None:
        items = [
            {
                "id": "M_NORMAL",
                "priority": "normal",
                "needs_reply": True,
                "age_seconds": 30.0,
                "stale_accepted": False,
            },
            {
                "id": "M_HIGH",
                "priority": "high",
                "needs_reply": False,
                "age_seconds": 0.0,
                "stale_accepted": False,
            },
            {
                "id": "M_URGENT",
                "priority": "urgent",
                "needs_reply": True,
                "age_seconds": 0.0,
                "stale_accepted": False,
            },
        ]
        t0 = 1_700_000_000.0
        # Seed a stale historical entry for a message no longer pending
        state = {
            "M_CLOSED": {
                "count": 2,
                "first_notified_at": t0 - 5000,
                "last_notified_at": t0 - 3000,
                "stale_accepted_notified": False,
            }
        }

        # At t0: normal (age 30 < 60) waits; high & urgent fire immediately; M_CLOSED pruned.
        due, state = watchdog.compute_due_alerts(
            items, state, now_ts=t0, sla_seconds=60.0, repeat_seconds=1800.0, max_reminders=2
        )
        self.assertEqual([a["id"] for a in due], ["M_HIGH", "M_URGENT"])
        self.assertNotIn("M_CLOSED", state)
        self.assertNotIn("M_NORMAL", state)

        # At t0 + 40s: M_NORMAL reaches age 70 >= 60 -> fires; M_HIGH/M_URGENT still in backoff.
        items[0]["age_seconds"] = 70.0
        items[1]["age_seconds"] = 40.0
        items[2]["age_seconds"] = 40.0
        due, state = watchdog.compute_due_alerts(
            items, state, now_ts=t0 + 40.0, sla_seconds=60.0, repeat_seconds=1800.0, max_reminders=2
        )
        self.assertEqual([a["id"] for a in due], ["M_NORMAL"])
        self.assertEqual(due[0]["alert_reason"], "sla")

        # At t0 + 950s (< 1800s repeat): M_NORMAL enters stale_accepted -> fires immediately once!
        items[0]["stale_accepted"] = True
        due, state = watchdog.compute_due_alerts(
            items, state, now_ts=t0 + 950.0, sla_seconds=60.0, repeat_seconds=1800.0, max_reminders=2
        )
        self.assertEqual([a["id"] for a in due], ["M_NORMAL"])
        self.assertEqual(due[0]["alert_reason"], "stale_accepted")
        self.assertEqual(state["M_NORMAL"]["count"], 2)
        self.assertTrue(state["M_NORMAL"]["stale_accepted_notified"])

        # At t0 + 1850s: M_HIGH & M_URGENT reach repeat interval (count 1 -> 2),
        # M_NORMAL already at max_reminders=2 so stays silent.
        due, state = watchdog.compute_due_alerts(
            items, state, now_ts=t0 + 1850.0, sla_seconds=60.0, repeat_seconds=1800.0, max_reminders=2
        )
        self.assertEqual([a["id"] for a in due], ["M_HIGH", "M_URGENT"])
        self.assertTrue(all(a["alert_reason"] == "repeat" for a in due))
        self.assertEqual(state["M_HIGH"]["count"], 2)

        # At t0 + 5000s: all reached max_reminders=2 -> zero alerts.
        due, state = watchdog.compute_due_alerts(
            items, state, now_ts=t0 + 5000.0, sla_seconds=60.0, repeat_seconds=1800.0, max_reminders=2
        )
        self.assertEqual(due, [])

        # When M_HIGH is closed (removed from items), state cleans it up automatically.
        due, state = watchdog.compute_due_alerts(
            [items[0]], state, now_ts=t0 + 6000.0, sla_seconds=60.0, repeat_seconds=1800.0, max_reminders=2
        )
        self.assertEqual(due, [])
        self.assertEqual(set(state.keys()), {"M_NORMAL"})

    def test_send_macos_notification_passes_untrusted_text_via_argv_only(self) -> None:
        evil_subject = '"; do shell script "rm -rf /" -- \'injected\''
        with patch.object(watchdog.sys, "platform", "darwin"), patch.object(
            watchdog.os.path, "exists", return_value=True
        ), patch.object(watchdog.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            ok = watchdog.send_macos_notification(
                "Agent Mail (agy)", "[question] codex", evil_subject
            )
            self.assertTrue(ok)
            mock_run.assert_called_once()
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[0], "/usr/bin/osascript")
            self.assertEqual(cmd[1], "-e")
            # Script source is static and NEVER contains the subject text
            self.assertEqual(cmd[2], watchdog.APPLESCRIPT_NOTIFY)
            self.assertNotIn("do shell script", cmd[2])
            self.assertEqual(cmd[3], "--")
            self.assertEqual(cmd[4], "Agent Mail (agy)")
            self.assertEqual(cmd[5], "[question] codex")
            self.assertEqual(cmd[6], evil_subject)

    def test_run_once_writes_atomic_status_and_is_strictly_read_only_on_mailbox(self) -> None:
        msg = self.store.send_message(
            "codex", "agy", "Need review", "please inspect", msg_type="review.request", priority="high"
        )
        msg_before = self._snapshot_tree(self.store.messages_dir)
        cur_before = self._snapshot_tree(self.store.cursors_dir)

        sent_calls = []

        def fake_notify(title: str, subtitle: str, body: str) -> bool:
            sent_calls.append((title, subtitle, body))
            return True

        t0 = parse_iso(msg["created_at"]).timestamp() + 5.0
        result = watchdog.run_once(
            self.store,
            "agy",
            self.state_dir,
            now_ts=t0,
            sla_seconds=60.0,
            dry_run=False,
            notifier=fake_notify,
        )
        self.assertEqual(result["pending_count"], 1)
        self.assertEqual(result["needs_reply_count"], 1)
        self.assertEqual(result["due_alert_count"], 1)
        self.assertEqual(len(sent_calls), 1)

        # Verify atomic files written and no stray .tmp files left behind
        status_path = self.state_dir / "status.json"
        notify_state_path = self.state_dir / "notify_state.json"
        self.assertTrue(status_path.exists())
        self.assertTrue(notify_state_path.exists())
        self.assertEqual(list(self.state_dir.glob("*.tmp")), [])
        loaded_status = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded_status["pending_count"], 1)
        loaded_state = json.loads(notify_state_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded_state[msg["id"]]["count"], 1)

        # Mailbox messages/ and cursors/ must be byte-for-byte untouched
        self.assertEqual(self._snapshot_tree(self.store.messages_dir), msg_before)
        self.assertEqual(self._snapshot_tree(self.store.cursors_dir), cur_before)

    def test_cli_once_dry_run_json_and_isolated_symlink_execution(self) -> None:
        msg = self.store.send_message(
            "codex", "agy", "CLI check", "body", msg_type="question", priority="urgent"
        )
        # Also test running via symlink + `python3 -I` isolated mode
        symlink_dir = self.root / "symlink_scripts"
        symlink_dir.mkdir(parents=True, exist_ok=True)
        symlink_path = symlink_dir / "agy_watchdog.py"
        symlink_path.symlink_to(WATCHDOG_SCRIPT)

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                str(symlink_path),
                "--home",
                str(self.home),
                "--agent",
                "agy",
                "--state-dir",
                str(self.state_dir),
                "--once",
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
        self.assertEqual(data["pending_count"], 1)
        self.assertEqual(data["due_alert_count"], 1)
        self.assertEqual(data["items"][0]["id"], msg["id"])
        self.assertIsNotNone(data["notification"])
        self.assertTrue(data["notification"]["dry_run"])
        self.assertFalse(data["notification"]["sent"])
        self.assertTrue((self.state_dir / "status.json").exists())
        # dry-run must not mutate notify_state.json
        self.assertFalse((self.state_dir / "notify_state.json").exists())

    @unittest.skipUnless(hasattr(select, "kqueue"), "macOS kqueue required")
    def test_kqueue_detects_message_arrival_and_daemon_handles_sigterm(self) -> None:
        stop = watchdog._StopSignal()
        # No events yet -> times out quickly
        self.assertFalse(
            watchdog._wait_kqueue_dirs([self.store.messages_dir], 0.12, stop)
        )

        # Spawn daemon with --dry-run, verify initial status.json, send a new mail,
        # verify status updates via kqueue, then send SIGTERM and verify clean exit 0.
        proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(WATCHDOG_SCRIPT),
                "--home",
                str(self.home),
                "--agent",
                "agy",
                "--state-dir",
                str(self.state_dir),
                "--poll-interval",
                "30",
                "--dry-run",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            status_path = self.state_dir / "status.json"
            deadline = time.monotonic() + 5.0
            while not status_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(status_path.exists(), "daemon did not write initial status.json")
            self.assertEqual(
                json.loads(status_path.read_text(encoding="utf-8"))["pending_count"], 0
            )

            # Arrive a new message -> kqueue + 1s debounce should update status.json well before 30s
            self.store.send_message(
                "codex", "agy", "Live kqueue mail", "wake up", msg_type="question", priority="urgent"
            )
            deadline = time.monotonic() + 5.0
            pending = 0
            while time.monotonic() < deadline:
                try:
                    pending = json.loads(status_path.read_text(encoding="utf-8"))["pending_count"]
                except Exception:
                    pending = 0
                if pending == 1:
                    break
                time.sleep(0.1)
            self.assertEqual(pending, 1)

            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "mail_home"
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.transcript = self.root / "transcript.jsonl"
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()

    def _run_hook_cli(
        self,
        stdin_text: str,
        extra_args: list | None = None,
        script: Path = HOOK_SCRIPT,
    ) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable,
            "-I",
            str(script),
            "--home",
            str(self.home),
            "--agent",
            "agy",
        ]
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_session_start_empty_and_non_empty(self) -> None:
        base_payload = {
            "hookEventName": "SessionStart",
            "conversationId": "conv-1",
            "artifactDirectoryPath": str(self.artifacts),
        }
        empty_res = mail_hook.handle_session_start(base_payload, self.store, "agy")
        self.assertEqual(empty_res, {})

        m1 = self.store.send_message(
            "codex", "agy", "Need design review", "please look", msg_type="review.request"
        )
        m2 = self.store.send_message(
            "cc", "agy", "Status note", "just fyi", msg_type="status"
        )

        res = mail_hook.handle_session_start(base_payload, self.store, "agy", max_items=5)
        self.assertEqual(set(res.keys()), {"injectSteps"})
        steps = res["injectSteps"]
        self.assertEqual(len(steps), 1)
        text = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn(m1["id"][:12], text)
        self.assertIn(m2["id"][:12], text)
        self.assertIn("amail inbox --as agy --unacked", text)
        self.assertIn("amail reply <id> --from agy --ack", text)

        state_file = self.artifacts / "scratch" / ".amail_hook_state.json"
        self.assertTrue(state_file.exists())
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(set(saved["reported_ids"]), {m1["id"], m2["id"]})

    def test_pre_invocation_debouncing_and_incremental_new_mail(self) -> None:
        m1 = self.store.send_message(
            "codex", "agy", "Initial question", "q1", msg_type="question"
        )
        start_payload = {
            "hookEventName": "SessionStart",
            "artifactDirectoryPath": str(self.artifacts),
        }
        mail_hook.handle_session_start(start_payload, self.store, "agy")

        # invocationNum > 0 must always be silent
        mid_turn = {
            "hookEventName": "PreInvocation",
            "invocationNum": 2,
            "artifactDirectoryPath": str(self.artifacts),
        }
        self.assertEqual(mail_hook.handle_pre_invocation(mid_turn, self.store, "agy"), {})

        # invocationNum == 0 with no new mail -> silent
        turn0 = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "artifactDirectoryPath": str(self.artifacts),
        }
        self.assertEqual(mail_hook.handle_pre_invocation(turn0, self.store, "agy"), {})

        # New message arrives -> invocationNum == 0 injects once
        m2 = self.store.send_message(
            "codex", "agy", "Follow-up urgent", "q2", msg_type="blocker", priority="urgent"
        )
        res = mail_hook.handle_pre_invocation(turn0, self.store, "agy")
        self.assertEqual(set(res.keys()), {"injectSteps"})
        text = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(m2["id"][:12], text)
        # Monotonic IDs created in one millisecond can share all 12 displayed
        # characters. Check both distinct subjects as well as the new prefix.
        self.assertIn("Follow-up urgent", text)
        self.assertNotIn("Initial question", text)
        if m1["id"][:12] != m2["id"][:12]:
            self.assertNotIn(m1["id"][:12], text)

        # Next invocationNum == 0 without newer mail -> silent again
        self.assertEqual(mail_hook.handle_pre_invocation(turn0, self.store, "agy"), {})

    def test_stop_allows_unrelated_session_and_non_terminal_conditions(self) -> None:
        m1 = self.store.send_message(
            "codex", "agy", "Pending question", "answer me", msg_type="question"
        )
        self.transcript.write_text('{"text": "working on unrelated feature"}\n', encoding="utf-8")

        # Unrelated session -> allow
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(self.transcript),
        }
        self.assertEqual(mail_hook.handle_stop(payload, self.store, "agy"), {"decision": "allow"})

        # Now mention the message ID in transcript
        self.transcript.write_text(
            f'{{"text": "checking mail {m1["id"][:12]} from codex"}}\n', encoding="utf-8"
        )

        # Non-NO_TOOL_CALL -> allow
        for reason in ("MAX_INVOCATIONS", "ERROR", "USER_CANCELED"):
            p = dict(payload, terminationReason=reason)
            self.assertEqual(mail_hook.handle_stop(p, self.store, "agy"), {"decision": "allow"})

        # fullyIdle == False -> allow
        self.assertEqual(
            mail_hook.handle_stop(dict(payload, fullyIdle=False), self.store, "agy"),
            {"decision": "allow"},
        )

        # continuationActive == True -> allow (prevent infinite loop)
        self.assertEqual(
            mail_hook.handle_stop(dict(payload, continuationActive=True), self.store, "agy"),
            {"decision": "allow"},
        )

    def test_stop_blocks_once_then_allows_after_reply_or_force_ack(self) -> None:
        m_pending = self.store.send_message(
            "codex", "agy", "Open question", "need reply", msg_type="question"
        )
        m_forced = self.store.send_message(
            "codex", "agy", "Old test question", "stale test", msg_type="question"
        )
        # Historical force-ack must NOT trigger Stop block
        self.store.mark_messages(
            "agy", [m_forced["id"]], read=True, ack=True, force=True, reason="historical cleanup"
        )

        # Transcript mentions ONLY the force-acked message -> allow
        self.transcript.write_text(f"discussed {m_forced['id']}\n", encoding="utf-8")
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(self.transcript),
        }
        self.assertEqual(mail_hook.handle_stop(payload, self.store, "agy"), {"decision": "allow"})

        # Transcript mentions the unreplied pending message (by 12-char prefix) -> continue!
        self.transcript.write_text(
            f"read inbox item {m_pending['id'][:12]} earlier\n", encoding="utf-8"
        )
        res = mail_hook.handle_stop(payload, self.store, "agy")
        self.assertEqual(res.get("decision"), "continue")
        self.assertIn("[AgentMail 闭环检查]", res.get("reason", ""))
        self.assertIn(m_pending["id"][:12], res.get("reason", ""))
        self.assertIn("amail reply", res.get("reason", ""))
        self.assertIn("mail_send(reply_to=..., ack_reply_to=true)", res.get("reason", ""))

        # After replying and acking -> allow
        self.store.send_message(
            "agy",
            "codex",
            "",
            "Here is my answer.",
            reply_to=m_pending["id"],
            ack_reply_to=True,
        )
        self.assertEqual(mail_hook.handle_stop(payload, self.store, "agy"), {"decision": "allow"})

    def test_cli_fail_open_on_corrupt_stdin_and_missing_home_and_symlink(self) -> None:
        symlink_dir = self.root / "symlink_hooks"
        symlink_dir.mkdir(parents=True, exist_ok=True)
        symlink_path = symlink_dir / "agy_mail_hook.py"
        symlink_path.symlink_to(HOOK_SCRIPT)

        # 1) Corrupt stdin -> exit 0, `{}` (and `{"decision": "allow"}` when --event Stop)
        p1 = self._run_hook_cli("{not valid json", script=symlink_path)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(json.loads(p1.stdout), {})

        p2 = self._run_hook_cli("{not valid json", extra_args=["--event", "Stop"], script=symlink_path)
        self.assertEqual(p2.returncode, 0)
        self.assertEqual(json.loads(p2.stdout), {"decision": "allow"})

        # 2) Non-existent mail home -> exit 0, fail-open, does not create the missing dir
        missing_home = self.root / "does_not_exist"
        payload = json.dumps(
            {
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "transcriptPath": str(self.transcript),
            }
        )
        p3 = subprocess.run(
            [
                sys.executable,
                "-I",
                str(symlink_path),
                "--home",
                str(missing_home),
                "--agent",
                "agy",
            ],
            input=payload,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p3.returncode, 0)
        self.assertEqual(json.loads(p3.stdout), {"decision": "allow"})
        self.assertFalse(missing_home.exists())

        # 3) Real SessionStart via CLI through symlink in -I mode
        m = self.store.send_message("codex", "agy", "CLI hook test", "hi", msg_type="question")
        start_in = json.dumps(
            {
                "hookEventName": "SessionStart",
                "artifactDirectoryPath": str(self.artifacts),
            }
        )
        p4 = self._run_hook_cli(start_in, script=symlink_path)
        self.assertEqual(p4.returncode, 0, msg=p4.stderr)
        out = json.loads(p4.stdout)
        self.assertIn(m["id"][:12], out["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_stop_reads_tail_of_large_transcript_and_matches_full_id(self) -> None:
        m = self.store.send_message(
            "codex", "agy", "Tail check", "needs reply", msg_type="question"
        )
        # Write > 600KB of padding followed by the full ID at the tail
        padding = "x" * (600 * 1024)
        self.transcript.write_text(f"{padding}\nchecked {m['id']}\n", encoding="utf-8")
        payload = {
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(self.transcript),
        }
        res = mail_hook.handle_stop(payload, self.store, "agy")
        self.assertEqual(res.get("decision"), "continue")
        self.assertIn(m["id"][:12], res.get("reason", ""))

    def test_stop_ignores_own_session_start_banner_in_jsonl_transcript(self) -> None:
        m = self.store.send_message(
            "codex", "agy", "Unrelated session check", "needs reply", msg_type="question"
        )
        start_res = mail_hook.handle_session_start(
            {"hookEventName": "SessionStart", "artifactDirectoryPath": str(self.artifacts)},
            self.store,
            "agy",
        )
        banner_text = start_res["injectSteps"][0]["systemMessage"]["systemMessage"]
        jsonl_lines = [
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Help me debug C++"}),
            json.dumps({"step_index": 1, "type": "SYSTEM_MESSAGE", "content": banner_text}),
            json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Done with C++"}),
        ]
        self.transcript.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
        stop_payload = {
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(self.transcript),
        }
        # Banner injected by SessionStart must NOT self-trigger Stop on an unrelated session
        self.assertEqual(
            mail_hook.handle_stop(stop_payload, self.store, "agy"),
            {"decision": "allow"},
        )
        # Once the agent actually touches the mail in a tool/planner step, Stop catches it
        jsonl_lines.append(
            json.dumps(
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "mail_read", "args": {"msg_id": m["id"]}}],
                }
            )
        )
        self.transcript.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
        res = mail_hook.handle_stop(stop_payload, self.store, "agy")
        self.assertEqual(res.get("decision"), "continue")
        self.assertIn(m["id"][:12], res.get("reason", ""))

    def test_hook_filters_bound_threads_from_unrelated_sessions(self) -> None:
        autopilot_dir = self.home / "tmp" / "agy-autopilot"
        autopilot_dir.mkdir(parents=True, exist_ok=True)
        (autopilot_dir / "sessions.json").write_text(
            json.dumps(
                {
                    "router": "conv-router",
                    "sessions": {
                        "conv-worker-a": {"project": "AgentMail", "keywords": ["amail"]},
                        "conv-worker-b": {"project": "DTE", "keywords": ["dte"]},
                    },
                }
            ),
            encoding="utf-8",
        )

        m_bound = self.store.send_message(
            "codex", "agy", "Worker A bound thread", "body a", msg_type="question"
        )
        m_explicit = self.store.send_message(
            "codex", "agy#conv-worker-b", "Worker B explicit", "body b", msg_type="question"
        )
        m_unbound = self.store.send_message(
            "codex", "agy", "General unbound mail", "body u", msg_type="question"
        )
        (autopilot_dir / "thread_bindings.json").write_text(
            json.dumps(
                {
                    m_bound["thread_id"]: {
                        "session_id": "conv-worker-a",
                        "updated_at": "2026-12-24T00:00:00Z",
                        "source": "auto",
                    }
                }
            ),
            encoding="utf-8",
        )

        # 1) Unrelated session: hides m_bound and m_explicit, shows only m_unbound
        unrelated_art = self.root / "art_unrelated"
        res_unrelated = mail_hook.handle_session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-unrelated",
                "artifactDirectoryPath": str(unrelated_art),
            },
            self.store,
            "agy",
        )
        text_unrelated = res_unrelated["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("General unbound mail", text_unrelated)
        self.assertNotIn("Worker A bound thread", text_unrelated)
        self.assertNotIn("Worker B explicit", text_unrelated)

        # PreInvocation in unrelated session: new mail bound to worker A must NOT spam unrelated session
        m_bound_reply = self.store.send_message(
            "codex", "agy", "", "follow-up for worker A", msg_type="question", reply_to=m_bound["id"]
        )
        res_pre_unrelated = mail_hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-unrelated",
                "artifactDirectoryPath": str(unrelated_art),
            },
            self.store,
            "agy",
        )
        self.assertEqual(res_pre_unrelated, {})

        # 2) Bound owner (conv-worker-a): sees m_bound, m_bound_reply, and m_unbound, but NOT m_explicit (worker-b)
        owner_art = self.root / "art_worker_a"
        res_owner = mail_hook.handle_session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-worker-a",
                "artifactDirectoryPath": str(owner_art),
            },
            self.store,
            "agy",
        )
        text_owner = res_owner["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Worker A bound thread", text_owner)
        self.assertIn(m_bound_reply["id"][:12], text_owner)
        self.assertIn("General unbound mail", text_owner)
        self.assertNotIn("Worker B explicit", text_owner)

        # 3) Router session: sees ALL pending messages
        router_art = self.root / "art_router"
        res_router = mail_hook.handle_session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-router",
                "artifactDirectoryPath": str(router_art),
            },
            self.store,
            "agy",
        )
        text_router = res_router["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Worker A bound thread", text_router)
        self.assertIn("Worker B explicit", text_router)
        self.assertIn("General unbound mail", text_router)

        # 4) Missing conversationId (and env unset) -> fallback to showing all
        no_cid_art = self.root / "art_no_cid"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            res_no_cid = mail_hook.handle_session_start(
                {
                    "hookEventName": "SessionStart",
                    "artifactDirectoryPath": str(no_cid_art),
                },
                self.store,
                "agy",
            )
        text_no_cid = res_no_cid["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Worker A bound thread", text_no_cid)
        self.assertIn("Worker B explicit", text_no_cid)
        self.assertIn("General unbound mail", text_no_cid)

        # 5) Fallback to ANTIGRAVITY_CONVERSATION_ID env var works too
        env_art = self.root / "art_env_cid"
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-unrelated"}):
            res_env = mail_hook.handle_session_start(
                {
                    "hookEventName": "SessionStart",
                    "artifactDirectoryPath": str(env_art),
                },
                self.store,
                "agy",
            )
        text_env = res_env["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("General unbound mail", text_env)
        self.assertNotIn("Worker A bound thread", text_env)
        self.assertNotIn("Worker B explicit", text_env)

    def test_hook_uses_desktop_core_owner_and_hub(self) -> None:
        from agent_mail.desktop import Desktop

        ws_r = self.root / "ws_r"
        ws_a = self.root / "ws_a"
        ws_b = self.root / "ws_b"
        ws_r.mkdir()
        ws_a.mkdir()
        ws_b.mkdir()

        core = Desktop(self.store, "agy")
        core.register("conv-hub", ws_r, repo="inbox", role="router")
        core.register("conv-worker-a", ws_a, repo="AgentMail", keywords=["amail"], role="worker")
        core.register("conv-worker-b", ws_b, repo="DTE", keywords=["dte"], role="worker")

        m_bound = self.store.send_message(
            "codex", "agy", "Desktop Worker A bound", "body a", msg_type="question"
        )
        core.bind(m_bound["thread_id"], "conv-worker-a", "codex", source="manual")

        m_delivered = self.store.send_message(
            "codex", "agy", "Desktop Worker B delivered", "body b", msg_type="question", repo="DTE"
        )
        choice_b = core.route(m_delivered)
        self.assertEqual(choice_b["session_id"], "conv-worker-b")
        self.assertTrue(core.reserve(m_delivered, choice_b))
        self.assertTrue(core.finish(m_delivered["id"], "delivered"))

        m_unbound = self.store.send_message(
            "codex", "agy", "Desktop Unbound mail", "body u", msg_type="question"
        )

        # 1) Desktop never broadcasts unbound mail to unrelated sessions
        res_unrelated = mail_hook.handle_session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-unrelated",
                "artifactDirectoryPath": str(self.root / "art_d_unrelated"),
            },
            self.store,
            "agy",
        )
        self.assertEqual(res_unrelated, {})

        # 2) PreInvocation in unrelated conversation suppresses new reply on worker A's bound thread
        self.store.send_message(
            "codex", "agy", "", "follow-up for worker A", msg_type="question", reply_to=m_bound["id"]
        )
        res_pre = mail_hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-unrelated",
                "artifactDirectoryPath": str(self.root / "art_d_unrelated"),
            },
            self.store,
            "agy",
        )
        self.assertEqual(res_pre, {})

        # 3) Worker A sees its own pending thread only
        res_a = mail_hook.handle_session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-worker-a",
                "artifactDirectoryPath": str(self.root / "art_d_a"),
            },
            self.store,
            "agy",
        )
        text_a = res_a["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Desktop Worker A bound", text_a)
        self.assertNotIn("Desktop Unbound mail", text_a)
        self.assertNotIn("Desktop Worker B delivered", text_a)

        # 4) Hub sees unassigned mail only
        res_hub = mail_hook.handle_session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-hub",
                "artifactDirectoryPath": str(self.root / "art_d_hub"),
            },
            self.store,
            "agy",
        )
        text_hub = res_hub["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn("Desktop Worker A bound", text_hub)
        self.assertNotIn("Desktop Worker B delivered", text_hub)
        self.assertIn("Desktop Unbound mail", text_hub)


if __name__ == "__main__":
    unittest.main()
