from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"
AMAIL_WATCH_BIN = REPO_ROOT / "bin" / "amail-watch"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.models import utc_now_iso
from agent_mail.store import MailStore, ValidationError
from agent_mail.watch import (
    AGY_DESKTOP_SKIP_REASON,
    AGY_DESKTOP_UNAVAILABLE_NOTE,
    MailWatcher,
    WATCH_AGENT_ID,
    build_adapter_command,
    build_trigger_prompt,
    default_watch_config,
    doctor_report,
    extract_session_id,
    load_watch_config,
    save_watch_config,
)


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("AGENT_MAIL_")
        and not k.startswith("AMAIL_")
        and not k.startswith("ANTIGRAVITY_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _git_bin() -> str:
    return "/usr/bin/git" if os.path.isfile("/usr/bin/git") else "git"


def _create_mock_adapter(
    directory: Path,
    name: str,
    adapter_kind: str,
    record_file: Path,
    session_id: str,
    exit_code: int = 0,
) -> Path:
    """Create a temporary executable Python script simulating an agent CLI."""
    script_path = directory / f"mock_{name}.py"
    payload = {
        "record_file": str(record_file),
        "adapter_kind": adapter_kind,
        "session_id": session_id,
        "exit_code": exit_code,
    }
    body = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"CFG = {json.dumps(payload)}\n"
        "entry = {\n"
        "    'argv': sys.argv[1:],\n"
        "    'cwd': os.getcwd(),\n"
        "    'env': {\n"
        "        'AGENT_MAIL_HOME': os.environ.get('AGENT_MAIL_HOME', ''),\n"
        "        'AGENT_MAIL_AGENT': os.environ.get('AGENT_MAIL_AGENT', ''),\n"
        "        'AMAIL_MSG_ID': os.environ.get('AMAIL_MSG_ID', ''),\n"
        "        'AMAIL_THREAD_ID': os.environ.get('AMAIL_THREAD_ID', ''),\n"
        "        'AMAIL_PLAN_ID': os.environ.get('AMAIL_PLAN_ID', ''),\n"
        "        'AMAIL_SESSION_ID': os.environ.get('AMAIL_SESSION_ID', ''),\n"
        "        'AMAIL_WORKSPACE': os.environ.get('AMAIL_WORKSPACE', ''),\n"
        "    },\n"
        "}\n"
        "with open(CFG['record_file'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(entry) + '\\n')\n"
        "kind = CFG['adapter_kind']\n"
        "sid = CFG['session_id']\n"
        "if kind == 'claude':\n"
        "    print(json.dumps({'type': 'result', 'session_id': sid, 'result': 'ok'}))\n"
        "elif kind == 'codex':\n"
        "    print(json.dumps({'type': 'thread.started', 'thread_id': sid}))\n"
        "    print(json.dumps({'type': 'turn.completed', 'status': 'ok'}))\n"
        "elif kind == 'agy':\n"
        "    print(json.dumps({'conversation_id': sid, 'status': 'done'}))\n"
        "else:\n"
        "    print(json.dumps({'session_id': sid, 'ok': True}))\n"
        "sys.exit(int(CFG['exit_code']))\n"
    )
    script_path.write_text(body, encoding="utf-8")
    mode = script_path.stat().st_mode
    script_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def _read_invocations(record_file: Path) -> List[Dict[str, Any]]:
    if not record_file.exists():
        return []
    lines = [ln.strip() for ln in record_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


class TestWatchAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self.store_home = Path("/tmp/agent_mail_test_store")
        self.workspace = "/tmp/sample_workspace"
        self.sample_msg: Dict[str, Any] = {
            "id": "01J00000000000000000000001",
            "thread_id": "01J00000000000000000000001",
            "plan_id": "plan-alpha",
            "from": "agy",
            "to": ["cc"],
            "type": "handoff",
            "subject": "Implement feature X",
            "body": "Please implement feature X.",
        }

    def test_build_adapter_command_claude_fresh_and_resume(self) -> None:
        cfg = {
            "permission_mode": "acceptEdits",
            "model": "claude-sonnet",
            "extra_args": ["--verbose"],
            "env": {"CUSTOM_FLAG": "1"},
        }
        cmd_fresh, env_fresh = build_adapter_command(
            adapter="claude",
            binary="/usr/local/bin/claude",
            prompt="handle this",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="cc",
            store_home=self.store_home,
            session_id=None,
        )
        self.assertEqual(
            cmd_fresh,
            [
                "/usr/local/bin/claude",
                "-p",
                "--output-format",
                "json",
                "--permission-mode",
                "acceptEdits",
                "--permission-prompts",
                "none",
                "--model",
                "claude-sonnet",
                "--verbose",
                "handle this",
            ],
        )
        self.assertNotIn("--resume", cmd_fresh)
        self.assertEqual(env_fresh["AGENT_MAIL_HOME"], str(self.store_home))
        self.assertEqual(env_fresh["AGENT_MAIL_AGENT"], "cc")
        self.assertEqual(env_fresh["AMAIL_SESSION_ID"], "")
        self.assertEqual(env_fresh["CUSTOM_FLAG"], "1")

        cmd_resume, env_resume = build_adapter_command(
            adapter="claude",
            binary="/usr/local/bin/claude",
            prompt="follow up",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="cc",
            store_home=self.store_home,
            session_id="sess-cc-42",
        )
        self.assertEqual(
            cmd_resume[:4],
            ["/usr/local/bin/claude", "-p", "--resume", "sess-cc-42"],
        )
        self.assertEqual(cmd_resume[-1], "follow up")
        self.assertEqual(env_resume["AMAIL_SESSION_ID"], "sess-cc-42")

    def test_build_adapter_command_codex_fresh_and_resume(self) -> None:
        cfg = {
            "sandbox": "workspace-write",
            "model": "o4-mini",
            "extra_args": ["--color", "never"],
        }
        cmd_fresh, _ = build_adapter_command(
            adapter="codex",
            binary="/opt/bin/codex",
            prompt="review PR",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="codex",
            store_home=self.store_home,
            session_id=None,
        )
        self.assertEqual(
            cmd_fresh,
            [
                "/opt/bin/codex",
                "exec",
                "-C",
                self.workspace,
                "--skip-git-repo-check",
                "--approve-for-me",
                "--json",
                "-m",
                "o4-mini",
                "--color",
                "never",
                "review PR",
            ],
        )

        cmd_resume, env_resume = build_adapter_command(
            adapter="codex",
            binary="/opt/bin/codex",
            prompt="follow up review",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="codex",
            store_home=self.store_home,
            session_id="thread-codex-99",
        )
        self.assertEqual(
            cmd_resume,
            [
                "/opt/bin/codex",
                "exec",
                "resume",
                "thread-codex-99",
                "--skip-git-repo-check",
                "--json",
                "-m",
                "o4-mini",
                "--color",
                "never",
                "follow up review",
            ],
        )
        self.assertEqual(env_resume["AMAIL_SESSION_ID"], "thread-codex-99")

    def test_build_adapter_command_agy_fresh_and_resume(self) -> None:
        cfg = {
            "mode": "accept-edits",
            "model": "gemini-pro",
            "extra_args": ["--quiet"],
        }
        cmd_fresh, _ = build_adapter_command(
            adapter="agy",
            binary="/opt/bin/agy",
            prompt="plan architecture",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="agy",
            store_home=self.store_home,
            session_id=None,
        )
        self.assertEqual(
            cmd_fresh,
            [
                "/opt/bin/agy",
                "-p",
                "plan architecture",
                "--output-format",
                "json",
                "--mode",
                "accept-edits",
                "--add-dir",
                self.workspace,
                "--model",
                "gemini-pro",
                "--quiet",
            ],
        )

        cmd_resume, env_resume = build_adapter_command(
            adapter="agy",
            binary="/opt/bin/agy",
            prompt="continue plan",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="agy",
            store_home=self.store_home,
            session_id="conv-agy-77",
        )
        self.assertEqual(
            cmd_resume,
            [
                "/opt/bin/agy",
                "-p",
                "continue plan",
                "--resume",
                "conv-agy-77",
                "--output-format",
                "json",
                "--mode",
                "accept-edits",
                "--model",
                "gemini-pro",
                "--quiet",
            ],
        )
        self.assertNotIn("--add-dir", cmd_resume)
        self.assertEqual(env_resume["AMAIL_SESSION_ID"], "conv-agy-77")

    def test_build_adapter_command_custom_command_fresh_and_resume(self) -> None:
        cfg = {
            "command_template": [
                "/usr/local/bin/custom-runner",
                "--agent",
                "{agent}",
                "--msg",
                "{msg_id}",
                "--plan",
                "{plan_id}",
                "--ws",
                "{workspace}",
                "--session",
                "{session_id}",
                "--prompt",
                "{prompt}",
            ],
            "extra_args": ["--strict"],
        }
        cmd_fresh, env_fresh = build_adapter_command(
            adapter="command",
            binary=None,
            prompt="do task",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="worker1",
            store_home=self.store_home,
            session_id=None,
        )
        self.assertEqual(
            cmd_fresh,
            [
                "/usr/local/bin/custom-runner",
                "--agent",
                "worker1",
                "--msg",
                self.sample_msg["id"],
                "--plan",
                "plan-alpha",
                "--ws",
                self.workspace,
                "--session",
                "",
                "--prompt",
                "do task",
                "--strict",
            ],
        )
        self.assertEqual(env_fresh["AMAIL_SESSION_ID"], "")

        cmd_resume, env_resume = build_adapter_command(
            adapter="command",
            binary=None,
            prompt="do next",
            workspace=self.workspace,
            agent_cfg=cfg,
            msg=self.sample_msg,
            agent_id="worker1",
            store_home=self.store_home,
            session_id="cmd-sess-88",
        )
        self.assertEqual(cmd_resume[10], "cmd-sess-88")
        self.assertEqual(env_resume["AMAIL_SESSION_ID"], "cmd-sess-88")

    def test_build_adapter_command_validation_errors(self) -> None:
        with self.assertRaises(ValidationError):
            build_adapter_command("claude", None, "p", self.workspace, {}, self.sample_msg, "cc", self.store_home)
        with self.assertRaises(ValidationError):
            build_adapter_command("codex", None, "p", self.workspace, {}, self.sample_msg, "codex", self.store_home)
        with self.assertRaises(ValidationError):
            build_adapter_command("agy", None, "p", self.workspace, {}, self.sample_msg, "agy", self.store_home)
        with self.assertRaises(ValidationError):
            build_adapter_command("command", None, "p", self.workspace, {"command_template": []}, self.sample_msg, "x", self.store_home)
        with self.assertRaises(ValidationError):
            build_adapter_command("unknown", "/bin/true", "p", self.workspace, {}, self.sample_msg, "x", self.store_home)

    def test_extract_session_id_all_adapters(self) -> None:
        # claude: JSON object & nested
        self.assertEqual(
            extract_session_id("claude", json.dumps({"type": "result", "session_id": "cc-123"})),
            "cc-123",
        )
        self.assertEqual(
            extract_session_id("claude", json.dumps({"data": {"session_id": "cc-nested"}})),
            "cc-nested",
        )

        # codex: JSONL stream, latest wins
        codex_jsonl = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "codex-t1"}),
                json.dumps({"type": "item.completed", "text": "done"}),
                json.dumps({"type": "thread.updated", "thread_id": "codex-t2"}),
            ]
        )
        self.assertEqual(extract_session_id("codex", codex_jsonl), "codex-t2")
        self.assertEqual(
            extract_session_id("codex", json.dumps({"session_id": "codex-fallback"})),
            "codex-fallback",
        )

        # agy: conversation_id, session_id, id, and embedded JSON
        self.assertEqual(
            extract_session_id("agy", json.dumps({"conversation_id": "agy-c1"})),
            "agy-c1",
        )
        self.assertEqual(
            extract_session_id("agy", "Starting...\n{\"result\": {\"id\": \"agy-id-2\"}}\nDone"),
            "agy-id-2",
        )

        # command: generic keys
        self.assertEqual(
            extract_session_id("command", json.dumps({"session_id": "cmd-1"})),
            "cmd-1",
        )
        self.assertEqual(
            extract_session_id("command", json.dumps({"thread_id": "cmd-2"})),
            "cmd-2",
        )
        self.assertEqual(
            extract_session_id("command", json.dumps({"conversation_id": "cmd-3"})),
            "cmd-3",
        )

        # empty or plain text returns None
        self.assertIsNone(extract_session_id("claude", ""))
        self.assertIsNone(extract_session_id("codex", "plain stdout without json"))


class TestWatchFiltering(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "mail_store"
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.mock_bin = _create_mock_adapter(
            self.root,
            "cc_filter",
            "claude",
            self.root / "filter_calls.jsonl",
            "sess-filter",
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_actionable_trigger_filtering(self) -> None:
        expected_trigger_ids = set()

        # 1. All 6 default actionable types should trigger
        for mtype in ("handoff", "review.request", "question", "blocker", "plan.propose", "decision"):
            m = self.store.send_message(
                from_agent="agy",
                to=["cc"],
                msg_type=mtype,
                subject=f"Trigger {mtype}",
                body=f"Testing {mtype}",
                expects_reply=False,
            )
            expected_trigger_ids.add(m["id"])

        # 2. status with expects_reply=True SHOULD trigger
        m_status_reply = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="status",
            subject="Status expecting reply",
            body="Please confirm",
            expects_reply=True,
        )
        expected_trigger_ids.add(m_status_reply["id"])

        # 3. status & note with expects_reply=False should NOT trigger
        self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="status",
            subject="FYI status",
            body="All good",
            expects_reply=False,
        )
        self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="note",
            subject="FYI note",
            body="Just a note",
            expects_reply=False,
        )

        # 4. Self-sent message should NOT trigger
        self.store.send_message(
            from_agent="cc",
            to=["cc"],
            msg_type="handoff",
            subject="Self memo",
            body="Reminder to self",
            expects_reply=True,
        )

        # 5. Acked message should NOT trigger
        m_acked = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Already acked",
            body="Handled already",
            expects_reply=True,
        )
        self.store.mark_messages(
            agent_id="cc", msg_ids=[m_acked["id"]], ack=True, force=True, reason="test fixture"
        )

        # 6. Archived message should NOT trigger
        m_archived = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="question",
            subject="Already archived",
            body="Archived item",
            expects_reply=True,
        )
        self.store.mark_messages(agent_id="cc", msg_ids=[m_archived["id"]], archive=True)

        # 7. Message from agent-mail-watch should NOT trigger
        self.store.send_message(
            from_agent=WATCH_AGENT_ID,
            to=["cc"],
            msg_type="blocker",
            subject="[Watch Breaker] internal notice",
            body="Should be ignored",
            expects_reply=True,
        )

        cfg = default_watch_config(unmatched_policy="spawn", agents=["cc"], workspace=str(self.ws))
        cfg["agents"]["cc"]["binary"] = str(self.mock_bin)
        watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)

        result = watcher.poll_once(dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["eligible_count"], len(expected_trigger_ids))
        dispatched_ids = {item["msg_id"] for item in result["dispatches"]}
        self.assertEqual(dispatched_ids, expected_trigger_ids)
        # Dry run must not persist state or invoke mock script
        self.assertFalse(watcher.state_path.exists())
        self.assertEqual(_read_invocations(self.root / "filter_calls.jsonl"), [])


class TestWatchEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "mail_store"
        self.ws_default = self.root / "ws_default"
        self.ws_default.mkdir()
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_e2e_all_four_adapters_idempotency_and_session_resume(self) -> None:
        rec_claude = self.root / "rec_claude.jsonl"
        rec_codex = self.root / "rec_codex.jsonl"
        rec_agy = self.root / "rec_agy.jsonl"
        rec_cmd = self.root / "rec_cmd.jsonl"

        bin_claude = _create_mock_adapter(self.root, "claude", "claude", rec_claude, "claude-sess-001")
        bin_codex = _create_mock_adapter(self.root, "codex", "codex", rec_codex, "codex-thread-002")
        bin_agy = _create_mock_adapter(self.root, "agy", "agy", rec_agy, "agy-conv-003")
        bin_cmd = _create_mock_adapter(self.root, "cmd", "command", rec_cmd, "cmd-sess-004")

        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["cc", "codex", "agy", "custom"],
            agy_adapter="agy",
            workspace=str(self.ws_default),
        )
        cfg["agents"]["cc"]["binary"] = str(bin_claude)
        cfg["agents"]["codex"]["binary"] = str(bin_codex)
        cfg["agents"]["agy"]["binary"] = str(bin_agy)
        cfg["agents"]["custom"]["adapter"] = "command"
        cfg["agents"]["custom"]["command_template"] = [
            str(bin_cmd),
            "--agent",
            "{agent}",
            "--resume-id",
            "{session_id}",
            "--prompt",
            "{prompt}",
        ]

        # Create a shared plan for cc & agy; leave codex & custom thread-only
        self.store.create_plan(
            title="Watch Integration Plan",
            created_by="human",
            plan_id="watch-plan",
            participants=["human", "cc", "agy"],
            body="Coordinate watch adapters",
        )

        m_cc = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            plan_id="watch-plan",
            subject="Task for Claude",
            body="First turn for cc",
        )
        m_codex = self.store.send_message(
            from_agent="human",
            to=["codex"],
            msg_type="review.request",
            subject="Task for Codex",
            body="First turn for codex",
        )
        m_agy = self.store.send_message(
            from_agent="human",
            to=["agy"],
            msg_type="plan.propose",
            plan_id="watch-plan",
            subject="Task for Agy",
            body="First turn for agy",
        )
        m_cmd = self.store.send_message(
            from_agent="human",
            to=["custom"],
            msg_type="question",
            subject="Task for Command",
            body="First turn for custom command",
        )

        watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)

        # First poll: all 4 dispatch freshly, capture session IDs, write logs
        res1 = watcher.poll_once()
        self.assertEqual(res1["eligible_count"], 4)
        by_agent1 = {d["agent"]: d for d in res1["dispatches"]}
        self.assertEqual(set(by_agent1.keys()), {"cc", "codex", "agy", "custom"})

        expected_sessions = {
            "cc": "claude-sess-001",
            "codex": "codex-thread-002",
            "agy": "agy-conv-003",
            "custom": "cmd-sess-004",
        }
        for aid, exp_sid in expected_sessions.items():
            rec = by_agent1[aid]
            self.assertEqual(rec["status"], "succeeded")
            self.assertEqual(rec["exit_code"], 0)
            self.assertEqual(rec["session_id"], exp_sid)
            log_file = Path(rec["log_file"])
            self.assertTrue(log_file.exists())
            self.assertEqual(
                log_file.parent.resolve(),
                (self.home / "tmp" / "watch" / "logs").resolve(),
            )
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn(f"session_id: {exp_sid}", log_text)
            self.assertIn("--- STDOUT ---", log_text)

        # Second poll immediately: idempotency ensures zero re-dispatches
        res2 = watcher.poll_once()
        self.assertEqual(res2["eligible_count"], 0)
        self.assertEqual(res2["dispatches"], [])
        self.assertEqual(len(_read_invocations(rec_claude)), 1)
        self.assertEqual(len(_read_invocations(rec_codex)), 1)
        self.assertEqual(len(_read_invocations(rec_agy)), 1)
        self.assertEqual(len(_read_invocations(rec_cmd)), 1)

        # Verify first invocations did NOT include resume flags
        self.assertNotIn("--resume", _read_invocations(rec_claude)[0]["argv"])
        self.assertNotIn("resume", _read_invocations(rec_codex)[0]["argv"])
        self.assertNotIn("--resume", _read_invocations(rec_agy)[0]["argv"])
        self.assertEqual(_read_invocations(rec_cmd)[0]["env"]["AMAIL_SESSION_ID"], "")

        # Send follow-up messages on the same plan/threads
        # For cc, send a brand-new thread under the SAME plan_id to test plan-level session resume
        self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            plan_id="watch-plan",
            subject="Follow-up on same plan",
            body="Second turn for cc via plan session",
        )
        # For codex, reply on the same thread (no plan_id) to test thread-level session resume
        self.store.send_message(
            from_agent="human",
            to=["codex"],
            msg_type="question",
            subject="Re: Task for Codex",
            reply_to=m_codex["id"],
            body="Second turn for codex via thread session",
        )
        # For agy, reply on the same thread/plan
        self.store.send_message(
            from_agent="human",
            to=["agy"],
            msg_type="decision",
            subject="Re: Task for Agy",
            reply_to=m_agy["id"],
            body="Second turn for agy",
        )
        # For custom command, reply on the same thread
        self.store.send_message(
            from_agent="human",
            to=["custom"],
            msg_type="handoff",
            subject="Re: Task for Command",
            reply_to=m_cmd["id"],
            body="Second turn for custom command",
        )

        res3 = watcher.poll_once()
        self.assertEqual(res3["eligible_count"], 4)
        self.assertTrue(all(d["status"] == "succeeded" for d in res3["dispatches"]))

        claude_calls = _read_invocations(rec_claude)
        codex_calls = _read_invocations(rec_codex)
        agy_calls = _read_invocations(rec_agy)
        cmd_calls = _read_invocations(rec_cmd)

        self.assertEqual(len(claude_calls), 2)
        self.assertEqual(len(codex_calls), 2)
        self.assertEqual(len(agy_calls), 2)
        self.assertEqual(len(cmd_calls), 2)

        # Verify --resume / exec resume / session_id on 2nd invocations
        self.assertIn("--resume", claude_calls[1]["argv"])
        idx_cc = claude_calls[1]["argv"].index("--resume")
        self.assertEqual(claude_calls[1]["argv"][idx_cc + 1], "claude-sess-001")

        self.assertEqual(
            codex_calls[1]["argv"][:5],
            ["exec", "resume", "codex-thread-002", "--skip-git-repo-check", "--json"],
        )

        self.assertIn("--resume", agy_calls[1]["argv"])
        idx_agy = agy_calls[1]["argv"].index("--resume")
        self.assertEqual(agy_calls[1]["argv"][idx_agy + 1], "agy-conv-003")
        self.assertNotIn("--add-dir", agy_calls[1]["argv"])

        idx_cmd = cmd_calls[1]["argv"].index("--resume-id")
        self.assertEqual(cmd_calls[1]["argv"][idx_cmd + 1], "cmd-sess-004")
        self.assertEqual(cmd_calls[1]["env"]["AMAIL_SESSION_ID"], "cmd-sess-004")

    def test_workspace_resolution_order(self) -> None:
        ws_agent = (self.root / "ws_agent").resolve()
        ws_repo = (self.root / "ws_repo").resolve()
        ws_global_plan = (self.root / "ws_global_plan").resolve()
        ws_agent_plan = (self.root / "ws_agent_plan").resolve()
        for d in (ws_agent, ws_repo, ws_global_plan, ws_agent_plan):
            d.mkdir()

        rec_file = self.root / "rec_ws.jsonl"
        mock_bin = _create_mock_adapter(self.root, "ws", "claude", rec_file, "sess-ws")

        cfg = default_watch_config(unmatched_policy="spawn", agents=["cc"], workspace=str(self.ws_default))
        cfg["plan_workspaces"] = {
            "global-plan": str(ws_global_plan),
            "override-plan": str(ws_global_plan),
        }
        cfg["agents"]["cc"]["binary"] = str(mock_bin)
        cfg["agents"]["cc"]["workspace"] = str(ws_agent)
        cfg["agents"]["cc"]["plan_workspaces"] = {"override-plan": str(ws_agent_plan)}

        # Case 1: agent plan_workspaces overrides global plan_workspaces & existing msg.repo
        m1 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            plan_id="override-plan",
            repo=str(ws_repo),
            subject="Case 1",
            body="Agent plan workspace wins",
        )
        # Case 2: global plan_workspaces wins over existing local msg.repo
        m2 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            plan_id="global-plan",
            repo=str(ws_repo),
            subject="Case 2",
            body="Global plan workspace wins",
        )
        # Case 3: existing local msg.repo wins over agent workspace
        m3 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo=str(ws_repo),
            subject="Case 3",
            body="Existing local repo wins",
        )
        # Case 4: non-existent msg.repo name falls back to agent workspace
        m4 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            repo="not-a-local-directory-name",
            subject="Case 4",
            body="Fallback to agent workspace",
        )

        watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)
        res = watcher.poll_once()
        by_msg = {d["msg_id"]: d for d in res["dispatches"]}

        self.assertEqual(Path(by_msg[m1["id"]]["workspace"]).resolve(), ws_agent_plan)
        self.assertEqual(Path(by_msg[m2["id"]]["workspace"]).resolve(), ws_global_plan)
        self.assertEqual(Path(by_msg[m3["id"]]["workspace"]).resolve(), ws_repo)
        self.assertEqual(Path(by_msg[m4["id"]]["workspace"]).resolve(), ws_agent)

        # Confirm the subprocess actually ran with cwd matching resolved workspace
        calls_by_msg = {c["env"]["AMAIL_MSG_ID"]: Path(c["cwd"]).resolve() for c in _read_invocations(rec_file)}
        self.assertEqual(calls_by_msg[m1["id"]], ws_agent_plan)
        self.assertEqual(calls_by_msg[m2["id"]], ws_global_plan)
        self.assertEqual(calls_by_msg[m3["id"]], ws_repo)
        self.assertEqual(calls_by_msg[m4["id"]], ws_agent)


class TestWatchCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "mail_store"
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.rec_file = self.root / "breaker_calls.jsonl"
        self.mock_bin = _create_mock_adapter(self.root, "breaker", "claude", self.rec_file, "sess-brk")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_watcher(self, max_auto_hops: int = 2) -> MailWatcher:
        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["cc"],
            workspace=str(self.ws),
            max_auto_hops=max_auto_hops,
            escalate_to="human",
        )
        cfg["agents"]["cc"]["binary"] = str(self.mock_bin)
        return MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)

    def test_max_auto_hops_breaker_no_spam_and_human_reset(self) -> None:
        watcher = self._make_watcher(max_auto_hops=2)

        # Hop 1
        m1 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Looping task",
            body="Round 1",
        )
        thread_id = m1["thread_id"]
        r1 = watcher.poll_once()
        self.assertEqual(len(r1["dispatches"]), 1)
        self.assertEqual(r1["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 1)

        # Hop 2
        m2 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="question",
            subject="Re: Looping task",
            reply_to=m1["id"],
            body="Round 2",
        )
        r2 = watcher.poll_once()
        self.assertEqual(len(r2["dispatches"]), 1)
        self.assertEqual(r2["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 2)

        # Hop 3 -> exceeds max_auto_hops=2: must NOT spawn adapter, mark escalated, send ONE blocker to human
        m3 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Re: Looping task",
            reply_to=m2["id"],
            body="Round 3 should trip breaker",
        )
        r3 = watcher.poll_once()
        self.assertEqual(len(r3["dispatches"]), 1)
        d3 = r3["dispatches"][0]
        self.assertEqual(d3["status"], "escalated")
        self.assertTrue(d3["escalation_msg_id"])
        self.assertEqual(len(_read_invocations(self.rec_file)), 2)

        thread_after_trip = self.store.get_thread(thread_id)
        breaker_msgs = [
            m
            for m in thread_after_trip["messages"]
            if m.get("from") == WATCH_AGENT_ID
            and m.get("type") == "blocker"
            and "[Watch Breaker]" in m.get("subject", "")
        ]
        self.assertEqual(len(breaker_msgs), 1)
        self.assertEqual(breaker_msgs[0]["to"], ["human"])

        # Message 4 while already tripped -> must NOT spawn adapter AND must NOT spam duplicate breaker message
        m4 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Re: Looping task",
            reply_to=m3["id"],
            body="Round 4 while breaker is open",
        )
        r4 = watcher.poll_once()
        self.assertEqual(len(r4["dispatches"]), 1)
        self.assertEqual(r4["dispatches"][0]["status"], "escalated")
        self.assertIsNone(r4["dispatches"][0]["escalation_msg_id"])
        self.assertEqual(len(_read_invocations(self.rec_file)), 2)

        thread_after_4 = self.store.get_thread(thread_id)
        breaker_msgs_4 = [
            m
            for m in thread_after_4["messages"]
            if m.get("from") == WATCH_AGENT_ID
            and "[Watch Breaker]" in m.get("subject", "")
        ]
        self.assertEqual(len(breaker_msgs_4), 1)

        # Human Reset Rule: human replies with type="decision" -> hop counter resets & dispatches cleanly
        m_human = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="decision",
            subject="Re: Looping task",
            reply_to=m4["id"],
            body="Approved, proceed with option B.",
        )
        r5 = watcher.poll_once()
        self.assertEqual(len(r5["dispatches"]), 1)
        self.assertEqual(r5["dispatches"][0]["msg_id"], m_human["id"])
        self.assertEqual(r5["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 3)

        status = watcher.get_status()
        hop_info = status["thread_hops"][thread_id]
        self.assertFalse(hop_info["escalated"])
        self.assertEqual(hop_info["count"], 1)
        self.assertEqual(hop_info["last_human_msg_id"], m_human["id"])

    def test_reset_hops_cli_subcommand(self) -> None:
        watcher = self._make_watcher(max_auto_hops=1)

        m1 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Breaker CLI reset test",
            body="Hop 1",
        )
        thread_id = m1["thread_id"]
        self.assertEqual(watcher.poll_once()["dispatches"][0]["status"], "succeeded")

        m2 = self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Re: Breaker CLI reset test",
            reply_to=m1["id"],
            body="Hop 2 trips breaker",
        )
        self.assertEqual(watcher.poll_once()["dispatches"][0]["status"], "escalated")
        self.assertTrue(watcher.get_status()["thread_hops"][thread_id]["escalated"])

        # Reset hops via CLI using a unique prefix of thread_id
        proc = subprocess.run(
            [
                sys.executable,
                str(AMAIL_BIN),
                "--home",
                str(self.home),
                "--node",
                "test-node",
                "--json",
                "watch",
                "reset-hops",
                thread_id[:12],
            ],
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        self.assertEqual(proc.returncode, 0, msg=f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        reset_out = json.loads(proc.stdout)
        self.assertEqual(reset_out["thread_id"], thread_id)
        self.assertEqual(reset_out["current"]["count"], 0)
        self.assertFalse(reset_out["current"]["escalated"])

        # Next message on the same thread should now dispatch cleanly
        self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="handoff",
            subject="Re: Breaker CLI reset test",
            reply_to=m2["id"],
            body="Hop after manual reset",
        )
        res_after = watcher.poll_once()
        self.assertEqual(len(res_after["dispatches"]), 1)
        self.assertEqual(res_after["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 2)


class TestWatchCLIAndGitSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.bare_remote = self.root / "remote.git"
        self.home = self.root / "mail_store"
        self.ws = self.root / "workspace"
        self.ws.mkdir()

        proc = subprocess.run(
            [_git_bin(), "init", "--bare", "-b", "main", str(self.bare_remote)],
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        if proc.returncode != 0:
            subprocess.run(
                [_git_bin(), "init", "--bare", str(self.bare_remote)],
                check=True,
                capture_output=True,
                text=True,
                env=_clean_env(),
            )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_json(self, binary: Path, args: List[str]) -> Any:
        cmd = [
            sys.executable,
            str(binary),
            "--home",
            str(self.home),
            "--node",
            "node-a",
            "--json",
            *args,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        if proc.returncode != 0:
            self.fail(
                f"Command failed (rc={proc.returncode}): {cmd}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout)

    def _git_output(self, cwd: Path, args: List[str]) -> str:
        proc = subprocess.run(
            [_git_bin(), *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        return proc.stdout.strip()

    def test_cli_subcommands_and_gitignore_during_sync(self) -> None:
        # 1. Init git-backed store attached to local bare remote
        init_res = self._run_json(
            AMAIL_BIN,
            ["init", "--git", "--remote", str(self.bare_remote), "--branch", "main"],
        )
        self.assertTrue(init_res["created"])

        # 2. amail watch init
        watch_init = self._run_json(
            AMAIL_BIN,
            [
                "watch",
                "init",
                "--agents",
                "cc,agy",
                "--agy-adapter", "agy",
                "--unmatched-policy", "spawn",
                "--workspace",
                str(self.ws),
                "--max-hops",
                "3",
            ],
        )
        self.assertTrue(watch_init["ok"])
        cfg_path = Path(watch_init["config_path"])
        self.assertTrue(cfg_path.exists())
        self.assertEqual(cfg_path.name, "watch.local.json")

        # Point configured binaries to mock executables so doctor & run are deterministic
        rec_file = self.root / "cli_calls.jsonl"
        mock_cc = _create_mock_adapter(self.root, "cli_cc", "claude", rec_file, "cli-sess-1")
        mock_agy = _create_mock_adapter(self.root, "cli_agy", "agy", rec_file, "cli-sess-2")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["agents"]["cc"]["binary"] = str(mock_cc)
        cfg["agents"]["agy"]["binary"] = str(mock_agy)
        save_watch_config(cfg, home=self.home, config_path=cfg_path)

        # 3. amail watch doctor --json (and standalone amail-watch doctor --json)
        doc = self._run_json(AMAIL_BIN, ["watch", "doctor"])
        self.assertTrue(doc["ok"])
        self.assertTrue(doc["store_initialized"])
        self.assertTrue(doc["git_enabled"])
        self.assertTrue(doc["gitignore_ok"])
        self.assertEqual(doc["missing_gitignore_entries"], [])
        self.assertTrue(doc["config_exists"])
        self.assertTrue(doc["agents"]["cc"]["available"])
        self.assertTrue(doc["agents"]["agy"]["available"])

        doc_standalone = self._run_json(AMAIL_WATCH_BIN, ["doctor"])
        self.assertTrue(doc_standalone["ok"])

        # 4. Send a triggering message
        sent = self._run_json(
            AMAIL_BIN,
            [
                "send",
                "--from",
                "human",
                "--to",
                "cc",
                "--type",
                "handoff",
                "--subject",
                "CLI watch test",
                "--body",
                "Execute via amail watch run",
            ],
        )
        msg_id = sent["id"]

        # 5. amail watch run --once --dry-run --json
        dry = self._run_json(AMAIL_BIN, ["watch", "run", "--once", "--dry-run"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["eligible_count"], 1)
        self.assertEqual(dry["dispatches"][0]["msg_id"], msg_id)
        self.assertEqual(dry["dispatches"][0]["status"], "dry_run")
        self.assertFalse((self.home / "tmp" / "watch" / "state.json").exists())

        # 6. amail watch run --once --json (real execution against mock)
        live = self._run_json(AMAIL_BIN, ["watch", "run", "--once"])
        self.assertFalse(live["dry_run"])
        self.assertEqual(live["eligible_count"], 1)
        self.assertEqual(live["dispatches"][0]["status"], "succeeded")
        self.assertEqual(live["dispatches"][0]["session_id"], "cli-sess-1")
        self.assertTrue((self.home / "tmp" / "watch" / "state.json").exists())
        self.assertTrue(Path(live["dispatches"][0]["log_file"]).exists())

        # 7. amail watch status --json
        st = self._run_json(AMAIL_BIN, ["watch", "status"])
        self.assertEqual(st["total_dispatches"], 1)
        self.assertEqual(st["counts_by_status"].get("succeeded"), 1)
        self.assertEqual(st["sessions"].get(f"cc::thread::{sent['thread_id']}"), "cli-sess-1")

        # 8. amail sync against bare remote: watch.local.json and tmp/watch/ MUST be excluded by .gitignore
        sync_res = self._run_json(AMAIL_BIN, ["sync"])
        self.assertTrue(sync_res["committed"])
        self.assertTrue(sync_res["pushed"])

        tracked_local = self._git_output(self.home, ["ls-tree", "-r", "--name-only", "HEAD"]).splitlines()
        tracked_remote = self._git_output(
            self.bare_remote,
            ["--git-dir", str(self.bare_remote), "ls-tree", "-r", "--name-only", "main"],
        ).splitlines()

        for tracked in (tracked_local, tracked_remote):
            self.assertTrue(any(p.startswith("messages/") for p in tracked), f"Expected message in {tracked}")
            self.assertIn(".gitignore", tracked)
            self.assertNotIn("watch.local.json", tracked)
            self.assertFalse(
                any(p.startswith("tmp/") for p in tracked),
                f"tmp/ files must never be committed to git: {tracked}",
            )

        # Working tree should be completely clean despite watch.local.json and tmp/watch/*
        porcelain = self._git_output(self.home, ["status", "--porcelain"])
        self.assertEqual(porcelain, "")


class _MockAgyDesktopServer:
    """Stdlib ThreadingHTTPServer mimicking Antigravity Desktop ConversationService."""

    def __init__(
        self,
        expected_csrf: str,
        conversation_id: str = "conv-mock-123",
        status_code: int = 200,
    ) -> None:
        self.expected_csrf = expected_csrf
        self.conversation_id = conversation_id
        self.status_code = status_code
        self.requests: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
                try:
                    parsed_body = json.loads(raw_body) if raw_body.strip() else {}
                except json.JSONDecodeError:
                    parsed_body = {"_raw": raw_body}

                record = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed_body,
                }
                with parent._lock:
                    parent.requests.append(record)

                if self.path != "/product.v1.ConversationService/CreateConversation":
                    self._send_json(404, {"error": "not found"})
                    return
                if self.headers.get("Connect-Protocol-Version") != "1":
                    self._send_json(400, {"error": "missing Connect-Protocol-Version"})
                    return
                if self.headers.get("x-antigravity-csrf-token") != parent.expected_csrf:
                    self._send_json(403, {"error": "invalid csrf token"})
                    return

                if parent.status_code != 200:
                    self._send_json(parent.status_code, {"error": "mock failure"})
                    return

                self._send_json(
                    200,
                    {
                        "conversation": {
                            "id": parent.conversation_id,
                            "state": {"runState": "RUN_STATE_RUNNING"},
                        }
                    },
                )

            def _send_json(self, code: int, data: Dict[str, Any]) -> None:
                encoded = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"127.0.0.1:{self._server.server_port}"
        self.url = f"http://{self.address}/product.v1.ConversationService/CreateConversation"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class TestWatchAgyDesktop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "mail_store"
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.secret_csrf = "csrf-secret-token-never-log-9f8e7d6c"
        self.mock_server = _MockAgyDesktopServer(
            expected_csrf=self.secret_csrf,
            conversation_id="conv-mock-123",
        )

    def tearDown(self) -> None:
        self.mock_server.close()
        self._tmpdir.cleanup()

    def test_agy_desktop_dry_run_dispatch_idempotency_and_no_secret_leak(self) -> None:
        self.store.create_plan(
            title="Desktop Integration Plan",
            created_by="human",
            plan_id="desktop-plan",
            participants=["human", "agy"],
            body="Coordinate via Antigravity Desktop",
        )
        msg = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            msg_type="review.request",
            plan_id="desktop-plan",
            subject="Review Desktop Adapter",
            body="Please review the agy-desktop adapter changes.",
        )

        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["agy"],
            workspace=str(self.ws),
            agy_adapter="agy-desktop",
        )
        cfg["agents"]["agy"]["project_id"] = "proj-desktop-77"
        cfg["agents"]["agy"]["model"] = "pro"
        cfg["agents"]["agy"]["tags"] = ["agent-mail", "priority-review"]
        cfg["agents"]["agy"]["title_prefix"] = "[Mail]"

        env_override = _clean_env(
            {
                "ANTIGRAVITY_LS_ADDRESS": self.mock_server.address,
                "ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf,
            }
        )
        with mock.patch.dict(os.environ, env_override, clear=True):
            watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)

            # 1. Dry run: returns command preview without HTTP call or secret leakage
            dry = watcher.poll_once(dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["eligible_count"], 1)
            self.assertEqual(len(self.mock_server.requests), 0)
            self.assertFalse(watcher.state_path.exists())
            self.assertNotIn(self.secret_csrf, json.dumps(dry))

            dry_item = dry["dispatches"][0]
            self.assertEqual(dry_item["status"], "dry_run")
            self.assertEqual(dry_item["adapter"], "agy-desktop")
            self.assertEqual(
                dry_item["command"][:4],
                [
                    "POST",
                    self.mock_server.url,
                    "title=[Mail] Review Desktop Adapter",
                    "tags=agent-mail,priority-review,desktop-plan",
                ],
            )

            # 2. Real dispatch: sends Connect HTTP+JSON POST, captures session_id, writes redacted log
            live = watcher.poll_once(dry_run=False)
            self.assertEqual(live["eligible_count"], 1)
            self.assertEqual(len(self.mock_server.requests), 1)

            rec = live["dispatches"][0]
            self.assertEqual(rec["status"], "succeeded")
            self.assertEqual(rec["http_status"], 200)
            self.assertEqual(rec["exit_code"], 0)
            self.assertEqual(rec["session_id"], "conv-mock-123")

            req = self.mock_server.requests[0]
            self.assertEqual(req["path"], "/product.v1.ConversationService/CreateConversation")
            self.assertEqual(req["headers"].get("content-type"), "application/json")
            self.assertEqual(req["headers"].get("connect-protocol-version"), "1")
            self.assertEqual(req["headers"].get("x-antigravity-csrf-token"), self.secret_csrf)
            self.assertEqual(req["body"]["title"], "[Mail] Review Desktop Adapter")
            self.assertEqual(req["body"]["projectId"], "proj-desktop-77")
            self.assertEqual(req["body"]["model"], "pro")
            self.assertEqual(req["body"]["tags"], ["agent-mail", "priority-review", "desktop-plan"])
            self.assertIsInstance(req["body"]["prompt"], list)
            self.assertEqual(len(req["body"]["prompt"]), 1)
            self.assertIn(msg["id"], req["body"]["prompt"][0]["text"])
            self.assertIn("Please review the agy-desktop adapter changes.", req["body"]["prompt"][0]["text"])

            # Verify CSRF token is NEVER in state.json or log file
            state_text = watcher.state_path.read_text(encoding="utf-8")
            self.assertIn("conv-mock-123", state_text)
            self.assertNotIn(self.secret_csrf, state_text)

            log_path = Path(rec["log_file"])
            self.assertTrue(log_path.exists())
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("x-antigravity-csrf-token: <redacted>", log_text)
            self.assertIn("http_status:200", log_text)
            self.assertIn("session_id: conv-mock-123", log_text)
            self.assertIn("RUN_STATE_RUNNING", log_text)
            self.assertNotIn(self.secret_csrf, log_text)

            # 3. Idempotency: second poll must not re-dispatch
            again = watcher.poll_once(dry_run=False)
            self.assertEqual(again["eligible_count"], 0)
            self.assertEqual(again["dispatches"], [])
            self.assertEqual(len(self.mock_server.requests), 1)

    def test_agy_desktop_omits_optional_model_and_accepts_http_scheme(self) -> None:
        self.store.send_message(
            from_agent="human",
            to=["agy"],
            msg_type="handoff",
            subject="Scheme and default model test",
            body="Use default Desktop model.",
        )
        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["agy"],
            workspace=str(self.ws),
            agy_adapter="agy-desktop",
        )
        # Pass http:// prefixed address via agent_cfg['env'] and ANTIGRAVITY_PROJECT_ID via os.environ
        cfg["agents"]["agy"]["env"] = {
            "ANTIGRAVITY_LS_ADDRESS": f"http://{self.mock_server.address}/",
            "ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf,
        }
        env_override = _clean_env({"ANTIGRAVITY_PROJECT_ID": "env-proj-99"})
        with mock.patch.dict(os.environ, env_override, clear=True):
            watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)
            res = watcher.poll_once()

        self.assertEqual(res["dispatches"][0]["status"], "succeeded")
        self.assertEqual(res["dispatches"][0]["session_id"], "conv-mock-123")
        req_body = self.mock_server.requests[0]["body"]
        self.assertEqual(req_body["projectId"], "env-proj-99")
        self.assertNotIn("model", req_body)
        self.assertEqual(req_body["tags"], ["agent-mail"])

    def test_agy_desktop_doctor_report_available_and_unavailable(self) -> None:
        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["agy"],
            workspace=str(self.ws),
            agy_adapter="agy-desktop",
        )
        cfg_path = save_watch_config(cfg, home=self.home)

        # Unavailable when env vars are absent
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            rep_missing = doctor_report(home=self.home, config_path=cfg_path)
        self.assertFalse(rep_missing["ok"])
        agy_missing = rep_missing["agents"]["agy"]
        self.assertEqual(agy_missing["adapter"], "agy-desktop")
        self.assertFalse(agy_missing["available"])
        self.assertEqual(agy_missing["binary"], "")
        self.assertEqual(agy_missing["note"], AGY_DESKTOP_UNAVAILABLE_NOTE)

        # Available when both ANTIGRAVITY_LS_ADDRESS & ANTIGRAVITY_CSRF_TOKEN are set
        env_present = _clean_env(
            {
                "ANTIGRAVITY_LS_ADDRESS": self.mock_server.address,
                "ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf,
            }
        )
        with mock.patch.dict(os.environ, env_present, clear=True):
            rep_ready = doctor_report(home=self.home, config_path=cfg_path)
        self.assertTrue(rep_ready["ok"])
        agy_ready = rep_ready["agents"]["agy"]
        self.assertTrue(agy_ready["available"])
        self.assertEqual(agy_ready["binary"], self.mock_server.url)
        self.assertEqual(agy_ready["note"], "")
        self.assertNotIn(self.secret_csrf, json.dumps(rep_ready))

    def test_agy_desktop_skip_when_unavailable_does_not_mark_dispatched(self) -> None:
        msg = self.store.send_message(
            from_agent="cc",
            to=["agy"],
            msg_type="handoff",
            subject="Desktop-only task",
            body="Handle inside Antigravity Desktop.",
        )
        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["agy"],
            workspace=str(self.ws),
            agy_adapter="agy-desktop",
        )

        # External terminal watcher: ANTIGRAVITY_LS_ADDRESS absent -> skip without poisoning state.json
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            ext_watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)
            ext_res = ext_watcher.poll_once()

        self.assertEqual(ext_res["eligible_count"], 1)
        self.assertEqual(len(ext_res["dispatches"]), 1)
        self.assertEqual(ext_res["dispatches"][0]["status"], "skipped")
        self.assertEqual(ext_res["dispatches"][0]["reason"], AGY_DESKTOP_SKIP_REASON)
        self.assertEqual(len(self.mock_server.requests), 0)
        # Must NOT record message in state.json or increment hops
        self.assertFalse(ext_watcher.state_path.exists())

        # Desktop-hosted watcher: env present -> picks up and dispatches the exact same message!
        desktop_env = _clean_env(
            {
                "ANTIGRAVITY_LS_ADDRESS": self.mock_server.address,
                "ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf,
            }
        )
        with mock.patch.dict(os.environ, desktop_env, clear=True):
            desktop_watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)
            desktop_res = desktop_watcher.poll_once()

        self.assertEqual(desktop_res["eligible_count"], 1)
        self.assertEqual(desktop_res["dispatches"][0]["msg_id"], msg["id"])
        self.assertEqual(desktop_res["dispatches"][0]["status"], "succeeded")
        self.assertEqual(desktop_res["dispatches"][0]["session_id"], "conv-mock-123")
        self.assertEqual(len(self.mock_server.requests), 1)

    def test_watch_init_agy_adapter_autodetect_override_and_no_secret_persist(self) -> None:
        def run_init(extra_args: List[str], env: Dict[str, str]) -> Dict[str, Any]:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(AMAIL_BIN),
                    "--home",
                    str(self.home),
                    "--node",
                    "test-node",
                    "--json",
                    "watch",
                    "init",
                    "--agents",
                    "agy,cc",
                    "--workspace",
                    str(self.ws),
                    *extra_args,
                ],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            return json.loads(proc.stdout)

        # 1. With Desktop env -> auto-selects agy-desktop, NEVER persists CSRF token
        desktop_env = _clean_env(
            {
                "ANTIGRAVITY_LS_ADDRESS": self.mock_server.address,
                "ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf,
            }
        )
        out1 = run_init([], desktop_env)
        self.assertEqual(out1["config"]["agents"]["agy"]["adapter"], "agy-desktop")
        cfg_file = Path(out1["config_path"])
        cfg_text = cfg_file.read_text(encoding="utf-8")
        self.assertNotIn(self.secret_csrf, cfg_text)
        self.assertNotIn(self.secret_csrf, json.dumps(out1))

        # 2. Explicit --agy-adapter agy overrides even when Desktop env is set
        out2 = run_init(["--agy-adapter", "agy", "--force"], desktop_env)
        self.assertEqual(out2["config"]["agents"]["agy"]["adapter"], "agy")

        # 3. Without Desktop env -> still Desktop, no CLI fallback
        out3 = run_init(["--force"], _clean_env())
        self.assertEqual(out3["config"]["agents"]["agy"]["adapter"], "agy-desktop")

        # 4. Explicit --agy-adapter agy-desktop overrides even without Desktop env
        out4 = run_init(["--agy-adapter", "agy-desktop", "--force"], _clean_env())
        self.assertEqual(out4["config"]["agents"]["agy"]["adapter"], "agy-desktop")

        # 5. save_watch_config strips ANTIGRAVITY_CSRF_TOKEN if present in agent env
        cfg_with_secret = out4["config"]
        cfg_with_secret["agents"]["agy"]["env"] = {"ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf}
        saved = save_watch_config(cfg_with_secret, home=self.home)
        self.assertNotIn(self.secret_csrf, saved.read_text(encoding="utf-8"))

    def test_concurrent_watchers_flock_state_integrity(self) -> None:
        rec_cc = self.root / "concurrent_cc.jsonl"
        mock_cc = _create_mock_adapter(self.root, "conc_cc", "claude", rec_cc, "cc-flock-sess")

        cfg = default_watch_config(
            unmatched_policy="spawn",
            agents=["cc", "agy"],
            workspace=str(self.ws),
            agy_adapter="agy-desktop",
        )
        cfg["agents"]["cc"]["binary"] = str(mock_cc)
        save_watch_config(cfg, home=self.home)

        m_cc = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Concurrent CC task",
            body="Run in watcher 1",
        )
        m_agy = self.store.send_message(
            from_agent="human",
            to=["agy"],
            msg_type="handoff",
            subject="Concurrent AGY task",
            body="Run in watcher 2",
        )

        env_cc = _clean_env()
        env_agy = _clean_env(
            {
                "ANTIGRAVITY_LS_ADDRESS": self.mock_server.address,
                "ANTIGRAVITY_CSRF_TOKEN": self.secret_csrf,
            }
        )

        base_cmd = [
            sys.executable,
            str(AMAIL_BIN),
            "--home",
            str(self.home),
            "--node",
            "test-node",
            "--json",
            "watch",
            "run",
            "--once",
        ]
        p_cc = subprocess.Popen(
            [*base_cmd, "--agents", "cc"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env_cc,
        )
        p_agy = subprocess.Popen(
            [*base_cmd, "--agents", "agy"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env_agy,
        )

        out_cc, err_cc = p_cc.communicate(timeout=30)
        out_agy, err_agy = p_agy.communicate(timeout=30)
        self.assertEqual(p_cc.returncode, 0, msg=f"CC STDOUT:{out_cc}\nSTDERR:{err_cc}")
        self.assertEqual(p_agy.returncode, 0, msg=f"AGY STDOUT:{out_agy}\nSTDERR:{err_agy}")

        res_cc = json.loads(out_cc)
        res_agy = json.loads(out_agy)
        self.assertEqual(res_cc["dispatches"][0]["status"], "succeeded")
        self.assertEqual(res_agy["dispatches"][0]["status"], "succeeded")

        # Verify lock file was created and BOTH state records persisted without clobbering
        lock_file = self.home / "tmp" / "watch" / "state.lock"
        self.assertTrue(lock_file.exists())

        state_file = self.home / "tmp" / "watch" / "state.json"
        state_text = state_file.read_text(encoding="utf-8")
        self.assertNotIn(self.secret_csrf, state_text)
        state = json.loads(state_text)
        self.assertIn(f"{m_cc['id']}::cc", state["dispatched"])
        self.assertIn(f"{m_agy['id']}::agy", state["dispatched"])
        self.assertEqual(state["dispatched"][f"{m_cc['id']}::cc"]["session_id"], "cc-flock-sess")
        self.assertEqual(state["dispatched"][f"{m_agy['id']}::agy"]["session_id"], "conv-mock-123")


class _BrokenPipeStream:
    """File-like stderr stand-in that raises BrokenPipeError on write/flush."""

    def __init__(self) -> None:
        self.writes = 0

    def write(self, _text: str) -> int:
        self.writes += 1
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self) -> None:
        raise BrokenPipeError(32, "Broken pipe")


class TestWatchRecoveryAndBrokenPipe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "mail_store"
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.rec_file = self.root / "recovery_calls.jsonl"
        self.mock_bin = _create_mock_adapter(
            self.root,
            "rec_cc",
            "claude",
            self.rec_file,
            "sess-recovery",
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _make_watcher(
        self,
        *,
        max_auto_hops: int = 5,
        timeout_seconds: int = 600,
        quiet: bool = True,
    ) -> MailWatcher:
        cfg = default_watch_config(
            agents=["cc"],
            workspace=str(self.ws),
            max_auto_hops=max_auto_hops,
            timeout_seconds=timeout_seconds,
            routing_mode="direct",
        )
        cfg["agents"]["cc"]["binary"] = str(self.mock_bin)
        return MailWatcher(home=self.home, node="test-node", config=cfg, quiet=quiet)

    def _dead_pid(self) -> int:
        proc = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.wait(timeout=10)
        return proc.pid

    def test_broken_pipe_in_log_does_not_abort_dispatch_or_stick_running(self) -> None:
        msg = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Broken pipe log test",
            body="Must finish dispatch even when stderr pipe is closed.",
        )
        watcher = self._make_watcher(quiet=False)
        broken_err = _BrokenPipeStream()

        with mock.patch.object(sys, "stderr", broken_err):
            res = watcher.poll_once()

        self.assertEqual(broken_err.writes, 1)
        self.assertTrue(watcher._stderr_broken)
        self.assertEqual(res["eligible_count"], 1)
        self.assertEqual(res["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 1)

        state = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["dispatched"][f"{msg['id']}::cc"]["status"], "succeeded")

        # Subsequent run_forever loop with broken stderr also survives cleanly
        self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Broken pipe daemon loop",
            body="Daemon loop must survive broken pipe.",
        )
        watcher2 = self._make_watcher(quiet=False)
        orig_poll = watcher2.poll_once

        def _poll_then_stop(**kwargs: Any) -> Dict[str, Any]:
            try:
                return orig_poll(**kwargs)
            finally:
                watcher2._stop_event.set()

        broken_err2 = _BrokenPipeStream()
        with mock.patch.object(sys, "stderr", broken_err2):
            with mock.patch.object(watcher2, "poll_once", side_effect=_poll_then_stop):
                rc = watcher2.run_forever(interval=0.01)

        self.assertEqual(rc, 0)
        self.assertTrue(watcher2._stderr_broken)
        self.assertEqual(len(_read_invocations(self.rec_file)), 2)

    def test_live_dispatch_records_pid_while_running(self) -> None:
        msg = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Check running PID",
            body="Verify pid is recorded in state while running.",
        )
        watcher = self._make_watcher()
        observed_running: Dict[str, Any] = {}
        state_path = watcher.state_path
        key = f"{msg['id']}::cc"

        # Wrap subprocess.run to inspect state.json while dispatch is in-flight
        orig_run = subprocess.run

        def _inspecting_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if state_path.exists():
                snap = json.loads(state_path.read_text(encoding="utf-8"))
                observed_running.update(snap.get("dispatched", {}).get(key) or {})
            return orig_run(*args, **kwargs)

        with mock.patch("agent_mail.watch.subprocess.run", side_effect=_inspecting_run):
            res = watcher.poll_once()

        self.assertEqual(res["dispatches"][0]["status"], "succeeded")
        self.assertEqual(observed_running.get("status"), "running")
        self.assertEqual(observed_running.get("pid"), os.getpid())

    def test_recover_orphaned_running_dead_pid_and_hop_rollback(self) -> None:
        msg = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Orphaned running dead PID",
            body="Recover and re-dispatch without falsely tripping max_auto_hops=1.",
        )
        thread_id = msg["thread_id"]
        dead_pid = self._dead_pid()
        watcher = self._make_watcher(max_auto_hops=1)

        watcher.state_path.parent.mkdir(parents=True, exist_ok=True)
        seeded = {
            "version": 1,
            "updated_at": utc_now_iso(),
            "dispatched": {
                f"{msg['id']}::cc": {
                    "msg_id": msg["id"],
                    "thread_id": thread_id,
                    "plan_id": None,
                    "agent": "cc",
                    "status": "running",
                    "pid": dead_pid,
                    "command": [],
                    "workspace": str(self.ws),
                    "started_at": utc_now_iso(),
                    "finished_at": None,
                    "exit_code": None,
                    "session_id": None,
                    "log_file": None,
                    "error": None,
                }
            },
            "thread_hops": {
                thread_id: {
                    "count": 1,
                    "last_human_msg_id": None,
                    "escalated": False,
                    "updated_at": utc_now_iso(),
                }
            },
            "sessions": {},
        }
        watcher.state_path.write_text(json.dumps(seeded), encoding="utf-8")

        # Dry run previews recovery without mutating state.json
        dry = watcher.poll_once(dry_run=True)
        self.assertEqual(dry["eligible_count"], 1)
        self.assertEqual(dry["dispatches"][0]["status"], "dry_run")
        self.assertEqual(dry["dispatches"][0]["hops_after"], 1)
        still_seeded = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertEqual(still_seeded["dispatched"][f"{msg['id']}::cc"]["status"], "running")

        # Real poll recovers dead-PID entry, rolls back hop, and dispatches cleanly
        live = watcher.poll_once(dry_run=False)
        self.assertEqual(live["eligible_count"], 1)
        self.assertEqual(live["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 1)

        after = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertEqual(after["dispatched"][f"{msg['id']}::cc"]["status"], "succeeded")
        self.assertEqual(after["thread_hops"][thread_id]["count"], 1)

    def test_running_with_live_pid_or_fresh_missing_pid_not_recovered_in_poll_once(self) -> None:
        m_live = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Active live PID",
            body="Do not recover active process.",
        )
        m_legacy = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Fresh legacy running without PID",
            body="Do not recover fresh missing-PID entry in poll_once.",
        )
        watcher = self._make_watcher()
        watcher.state_path.parent.mkdir(parents=True, exist_ok=True)
        now_iso = utc_now_iso()
        seeded = {
            "version": 1,
            "updated_at": now_iso,
            "dispatched": {
                f"{m_live['id']}::cc": {
                    "msg_id": m_live["id"],
                    "thread_id": m_live["thread_id"],
                    "agent": "cc",
                    "status": "running",
                    "pid": os.getpid(),
                    "started_at": now_iso,
                },
                f"{m_legacy['id']}::cc": {
                    "msg_id": m_legacy["id"],
                    "thread_id": m_legacy["thread_id"],
                    "agent": "cc",
                    "status": "running",
                    "started_at": now_iso,
                },
            },
            "thread_hops": {},
            "sessions": {},
        }
        watcher.state_path.write_text(json.dumps(seeded), encoding="utf-8")

        res = watcher.poll_once()
        self.assertEqual(res["eligible_count"], 0)
        self.assertEqual(res["dispatches"], [])
        self.assertEqual(_read_invocations(self.rec_file), [])

        after = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertEqual(after["dispatched"][f"{m_live['id']}::cc"]["status"], "running")
        self.assertEqual(after["dispatched"][f"{m_legacy['id']}::cc"]["status"], "running")

    def test_stale_running_exceeded_timeout_recovered_in_poll_once(self) -> None:
        msg = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Timed-out running",
            body="Should recover when started_at exceeded timeout + grace.",
        )
        watcher = self._make_watcher(timeout_seconds=1)
        watcher.state_path.parent.mkdir(parents=True, exist_ok=True)
        seeded = {
            "version": 1,
            "updated_at": utc_now_iso(),
            "dispatched": {
                f"{msg['id']}::cc": {
                    "msg_id": msg["id"],
                    "thread_id": msg["thread_id"],
                    "agent": "cc",
                    "status": "running",
                    "pid": os.getpid(),
                    "started_at": "2020-01-01T00:00:00.000Z",
                }
            },
            "thread_hops": {
                msg["thread_id"]: {"count": 1, "last_human_msg_id": None, "escalated": False}
            },
            "sessions": {},
        }
        watcher.state_path.write_text(json.dumps(seeded), encoding="utf-8")

        res = watcher.poll_once()
        self.assertEqual(res["eligible_count"], 1)
        self.assertEqual(res["dispatches"][0]["status"], "succeeded")
        self.assertEqual(len(_read_invocations(self.rec_file)), 1)

    @unittest.skipIf(fcntl is None, "POSIX fcntl required for watch.lock test")
    def test_run_forever_startup_recovers_missing_pid_only_when_exclusive(self) -> None:
        msg = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Legacy missing-PID startup recovery",
            body="Recover when watch.lock exclusive succeeds at daemon startup.",
        )
        watcher = self._make_watcher(max_auto_hops=1)
        watcher.state_path.parent.mkdir(parents=True, exist_ok=True)
        now_iso = utc_now_iso()
        seeded = {
            "version": 1,
            "updated_at": now_iso,
            "dispatched": {
                f"{msg['id']}::cc": {
                    "msg_id": msg["id"],
                    "thread_id": msg["thread_id"],
                    "agent": "cc",
                    "status": "running",
                    "started_at": now_iso,
                }
            },
            "thread_hops": {
                msg["thread_id"]: {"count": 1, "last_human_msg_id": None, "escalated": False}
            },
            "sessions": {},
        }
        watcher.state_path.write_text(json.dumps(seeded), encoding="utf-8")

        def _run_one_cycle(w: MailWatcher) -> None:
            orig_poll = w.poll_once

            def _once(**kwargs: Any) -> Dict[str, Any]:
                try:
                    return orig_poll(**kwargs)
                finally:
                    w._stop_event.set()

            with mock.patch.object(w, "poll_once", side_effect=_once):
                rc = w.run_forever(interval=0.01)
                self.assertEqual(rc, 0)

        # 1. With another watcher holding LOCK_SH, startup does NOT clobber missing-PID entry
        watcher.watch_lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(watcher.watch_lock_path, "a+", encoding="utf-8") as ext_lock:
            fcntl.flock(ext_lock.fileno(), fcntl.LOCK_SH)
            try:
                _run_one_cycle(watcher)
            finally:
                fcntl.flock(ext_lock.fileno(), fcntl.LOCK_UN)

        self.assertEqual(_read_invocations(self.rec_file), [])
        mid_state = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertEqual(mid_state["dispatched"][f"{msg['id']}::cc"]["status"], "running")

        # 2. Without external lock, startup acquires LOCK_EX, recovers missing-PID, and dispatches
        _run_one_cycle(watcher)
        self.assertEqual(len(_read_invocations(self.rec_file)), 1)
        final_state = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertEqual(final_state["dispatched"][f"{msg['id']}::cc"]["status"], "succeeded")
        self.assertEqual(final_state["thread_hops"][msg["thread_id"]]["count"], 1)

    def test_unexpected_exception_and_keyboard_interrupt_do_not_orphan_running(self) -> None:
        m_err = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="Unexpected exception",
            body="Should record failed instead of running.",
        )
        watcher = self._make_watcher()
        with mock.patch("agent_mail.watch.subprocess.run", side_effect=RuntimeError("boom")):
            res_err = watcher.poll_once()
        self.assertEqual(res_err["dispatches"][0]["status"], "failed")
        self.assertIn("boom", res_err["dispatches"][0]["error"])

        m_kb = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="handoff",
            subject="KeyboardInterrupt rollback",
            body="Should roll back running + hop on interrupt.",
        )
        with mock.patch("agent_mail.watch.subprocess.run", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                watcher.poll_once()

        state = json.loads(watcher.state_path.read_text(encoding="utf-8"))
        self.assertNotIn(f"{m_kb['id']}::cc", state["dispatched"])
        self.assertEqual(state["thread_hops"][m_kb["thread_id"]]["count"], 0)


class TestWatchAlwaysTriggerFromAndPromptSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.home = self.root / "mail_store"
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.store = MailStore(home=self.home, node="test-node")
        self.store.init()
        self.mock_bin = _create_mock_adapter(
            self.root,
            "atf_cc",
            "claude",
            self.root / "atf_calls.jsonl",
            "sess-atf",
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_always_trigger_from_direct_to_vs_cc_and_empty_override(self) -> None:
        self.store.create_plan(
            title="Plan Alpha",
            created_by="human",
            plan_id="plan-a",
            participants=["human", "cc"],
            body="Plan for cc",
        )
        self.store.create_plan(
            title="Plan Beta",
            created_by="human",
            plan_id="plan-b",
            participants=["human", "agy"],
            body="Plan without cc",
        )

        # Should trigger: human -> cc (note, expects_reply=False)
        m_direct = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="note",
            subject="Direct note from human",
            body="Please check this.",
            expects_reply=False,
        )
        # Should trigger: human -> cc#sess (note, expects_reply=False)
        m_session_addr = self.store.send_message(
            from_agent="human",
            to=["cc#mobile"],
            msg_type="status",
            subject="Session-addressed status from human",
            body="Handle on mobile session.",
            expects_reply=False,
        )
        # Should trigger: human -> all (note, expects_reply=False)
        m_all = self.store.send_message(
            from_agent="human",
            to=["all"],
            msg_type="note",
            subject="Broadcast note from human",
            body="Everyone check.",
            expects_reply=False,
        )
        # Should trigger: human -> @plan:plan-a where cc is a participant
        m_plan = self.store.send_message(
            from_agent="human",
            to=["@plan:plan-a"],
            msg_type="note",
            subject="Plan note for participants",
            body="Plan A update.",
            expects_reply=False,
        )
        # Should NOT trigger cc: cc is only in cc (not in to)
        self.store.send_message(
            from_agent="human",
            to=["agy"],
            cc=["cc"],
            msg_type="note",
            subject="CC-only note from human",
            body="FYI only.",
            expects_reply=False,
        )
        # Should NOT trigger cc: @plan:plan-b in to (cc not participant), cc only in cc
        self.store.send_message(
            from_agent="human",
            to=["@plan:plan-b"],
            cc=["cc"],
            msg_type="note",
            subject="Other plan in to, cc in cc",
            body="FYI only.",
            expects_reply=False,
        )
        # Should NOT trigger cc: non-human sender with note + expects_reply=False
        self.store.send_message(
            from_agent="agy",
            to=["cc"],
            msg_type="note",
            subject="Peer FYI note",
            body="No trigger.",
            expects_reply=False,
        )

        cfg = default_watch_config(unmatched_policy="spawn", agents=["cc"], workspace=str(self.ws))
        self.assertEqual(cfg["always_trigger_from"], ["human"])
        cfg["agents"]["cc"]["binary"] = str(self.mock_bin)

        watcher = MailWatcher(home=self.home, node="test-node", config=cfg, quiet=True)
        dry = watcher.poll_once(dry_run=True)
        dispatched_ids = {d["msg_id"] for d in dry["dispatches"]}
        self.assertEqual(
            dispatched_ids,
            {m_direct["id"], m_session_addr["id"], m_all["id"], m_plan["id"]},
        )

        # Explicitly disabling always_trigger_from=[] suppresses all 4 note/status messages
        cfg_disabled = default_watch_config(agents=["cc"], workspace=str(self.ws))
        cfg_disabled["always_trigger_from"] = []
        cfg_disabled["agents"]["cc"]["binary"] = str(self.mock_bin)
        watcher_disabled = MailWatcher(
            home=self.home, node="test-node", config=cfg_disabled, quiet=True
        )
        dry_disabled = watcher_disabled.poll_once(dry_run=True)
        self.assertEqual(dry_disabled["eligible_count"], 0)
        self.assertEqual(dry_disabled["dispatches"], [])

    def test_always_trigger_from_config_roundtrip_and_doctor(self) -> None:
        cfg = default_watch_config(agents=["cc"], workspace=str(self.ws))
        cfg["agents"]["cc"]["binary"] = str(self.mock_bin)
        cfg["always_trigger_from"] = ["Human", "ops,human"]
        cfg_path = save_watch_config(cfg, home=self.home)

        loaded = load_watch_config(home=self.home, config_path=cfg_path)
        self.assertEqual(loaded["always_trigger_from"], ["human", "ops"])

        rep = doctor_report(home=self.home, config_path=cfg_path)
        self.assertEqual(rep["settings"]["always_trigger_from"], ["human", "ops"])

        # Backward compat: older config without always_trigger_from falls back to ["human"]
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        del raw["always_trigger_from"]
        cfg_path.write_text(json.dumps(raw), encoding="utf-8")
        loaded_legacy = load_watch_config(home=self.home, config_path=cfg_path)
        self.assertEqual(loaded_legacy["always_trigger_from"], ["human"])

    def test_build_trigger_prompt_mentions_sync_in_reply_and_ack(self) -> None:
        msg = self.store.send_message(
            from_agent="human",
            to=["cc"],
            msg_type="note",
            subject="Remote sync check",
            body="Reply and sync.",
        )
        prompt = build_trigger_prompt(msg=msg, agent_id="cc", store_home=self.home)
        self.assertIn("4. **Reply & Acknowledge (Anti-Loop)**", prompt)
        self.assertIn("mail_sync", prompt)
        self.assertIn("amail sync", prompt)


if __name__ == "__main__":
    unittest.main()
