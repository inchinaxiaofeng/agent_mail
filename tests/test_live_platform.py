"""Portable smoke tests. No mailbox, model account or network access required."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_mail import live_platform as platform, room_git, team_live
from agent_mail.room_live import dbopen
from agent_mail.store import ValidationError
from agent_mail.sync import _file_lock


class LivePlatform(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "test 用户"
        platform.private_directory(self.root)

    def test_team_signature_roundtrip(self):
        from agent_mail import team_signing
        from agent_mail.models import Message
        mail = Message("example", "question", "cc@alice", ["agy@bob"], "问题", "你好\r\n",
                       "2026-10-01T00:00:00Z", "test", "example")
        with patch("agent_mail.mailboxes.config", return_value=self.root / "config.json"):
            public = team_signing.sign("team", mail)
            self.assertEqual(team_signing.verify("team", mail), public)
            self.assertEqual(mail.body, "你好\n")
            box = dict(me="human@alice", local_agents=["cc@alice"], repository="demo/mail",
                       store_id="team", repository_id="123")
            body = "/amail agy@bob from cc@alice\n能复现吗？"
            url = "https://github.com/demo/mail/issues/1#issuecomment-2"
            with patch.object(room_git, "sender_key", return_value=public):
                request = room_git.signed(box, url, "agy@bob", body, "cc@alice")
                event = {"request": request, "body": body}
                self.assertEqual(room_git.verify(box, event, 2), "能复现吗？")
            platform.ensure_private_file(self.root / "test.wake", touch=True)

    def test_private_database(self):
        with patch("agent_mail.mailboxes.config", return_value=self.root / "config.json"):
            for _ in range(2):
                with dbopen() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM room_in").fetchone()[0], 0)
        path = self.root / "receivers.sqlite3"
        self.assertTrue(platform.private_file(path))
        if os.name == "nt":
            import win32security as security
            sd = security.GetFileSecurity(str(path), security.DACL_SECURITY_INFORMATION)
            acl = sd.GetSecurityDescriptorDacl()
            acl.AddAccessAllowedAce(security.ACL_REVISION, 1, security.ConvertStringSidToSid("S-1-1-0"))
            sd.SetSecurityDescriptorDacl(True, acl, False)
            security.SetFileSecurity(str(path), security.DACL_SECURITY_INFORMATION, sd)
        else:
            path.chmod(0o644)
        with self.assertRaises(ValidationError):
            platform.ensure_private_file(path)

    def test_lock_serializes_receivers(self):
        path = self.root / "sync.lock"
        entered = threading.Event()
        def other():
            entered.set()
            with _file_lock(path):
                return True

        with ThreadPoolExecutor(1) as pool:
            with _file_lock(path):
                future = pool.submit(other)
                self.assertTrue(entered.wait(5))
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertTrue(future.result(timeout=5))

    def test_single_agy_invocation(self):
        def run(cmd, **kw):
            self.assertNotIn("GH_TOKEN", kw["env"])
            if os.name == "nt":
                self.assertIn("SYSTEMROOT", kw["env"])
            profile = next((Path(kw["cwd"]) / ".agents" / "agents").glob("*.md"))
            data = profile.read_text(encoding="utf-8")
            self.assertIn("excludeDefaultComponents: true", data)
            self.assertIn("tools: []", data)
            self.assertNotIn("邮件测试", data)
            self.assertIn("邮件测试", cmd[-1])
            result = dict(status="SUCCESS", num_turns=1, response='{"answer":"收到"}')
            return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(event="result", result=result)))

        with patch.object(Path, "home", return_value=self.root), patch.dict(os.environ, GH_TOKEN="test"), \
                patch("shutil.which", return_value="agy.exe"), patch("subprocess.run", side_effect=run) as invoke:
            answer = team_live._model_agy("test", [dict(speaker="peer", subject="Q", body="邮件测试")])
            self.assertEqual(answer, "收到")
            invoke.assert_called_once()
        if os.name == "nt":
            with self.assertRaises(ValidationError):
                platform.agy_command("agy.cmd")

    def test_linux_config_mask_is_optional(self):
        config = self.root / ".gemini" / "config" / "mcp_config.json"
        config.parent.mkdir(parents=True)
        config.write_bytes(b"original")
        with patch.object(Path, "home", return_value=self.root), patch.object(sys, "platform", "linux"), \
                patch("os.access", return_value=True), patch("subprocess.run") as probe:
            probe.return_value.returncode = 0
            cmd = platform.agy_command("agy", self.root)
            self.assertEqual(cmd[-3:], [str(config.resolve()), "--", "agy"])
            self.assertEqual(probe.call_args.args[0], cmd[:-1] + ["/bin/true"])
            self.assertEqual(json.loads((self.root / "no-mcp.json").read_bytes()), {"mcpServers": {}})
            probe.return_value.returncode = 1
            self.assertEqual(platform.agy_command("agy", self.root), ["agy"])
            self.assertEqual(config.read_bytes(), b"original")

    def test_actions_have_stable_line_endings(self):
        for data in (room_git.WORKFLOW, room_git.AGENT_WORKFLOW):
            self.assertNotIn(b"\r", data)
