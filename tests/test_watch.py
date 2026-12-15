from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
AMAIL_BIN = REPO_ROOT / "bin" / "amail"
AMAIL_WATCH_BIN = REPO_ROOT / "bin" / "amail-watch"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.store import MailStore, ValidationError
from agent_mail.watch import (
    MailWatcher,
    WATCH_AGENT_ID,
    build_adapter_command,
    default_watch_config,
    extract_session_id,
    save_watch_config,
)


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("AGENT_MAIL_") and not k.startswith("AMAIL_")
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
                "-s",
                "workspace-write",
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
        self.store.mark_messages(agent_id="cc", msg_ids=[m_acked["id"]], ack=True)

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

        cfg = default_watch_config(agents=["cc"], workspace=str(self.ws))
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
            agents=["cc", "codex", "agy", "custom"],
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

        self.assertEqual(codex_calls[1]["argv"][:4], ["exec", "resume", "codex-thread-002", "--json"])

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

        cfg = default_watch_config(agents=["cc"], workspace=str(self.ws_default))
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


if __name__ == "__main__":
    unittest.main()
