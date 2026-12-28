"""Windows startup integration runs only on a disposable GitHub-hosted runner."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_mail import team_service as service
from agent_mail.store import ValidationError


class TeamService(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "用户 & space"
        self.root.mkdir()
        self.shortcut = self.root / "Startup" / "Agent Mail Team Sync.lnk"
        self.python = self.root / "pythonw.exe"
        self.python.touch()
        self.runtime = Mock()
        self.active = False
        self.runtime.running.side_effect = lambda: self.active
        self.runtime.stop.side_effect = lambda: setattr(self, "active", False)
        def start(*args, **kwargs):
            self.active = True
            return Mock()

        self.popen = Mock(side_effect=start)
        patches = (
            patch.object(service.mb, "config", return_value=self.root / "mailboxes.json"),
            patch.object(service, "_shortcut", return_value=self.shortcut),
            patch.object(service, "_link", side_effect=self.fake_link),
            patch.object(sys, "executable", str(self.root / "python.exe")),
            patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
            patch.object(subprocess, "Popen", self.popen),
            patch("agent_mail.team_runtime", self.runtime, create=True),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def fake_link(self, path, executable=None):
        if executable:
            path.write_text(json.dumps([str(executable), str(service._workdir())]))
            return
        try:
            return tuple(map(Path, json.loads(path.read_text())))
        except ValueError as exc:
            raise ValidationError("unrelated shortcut") from exc

    def test_install_repeat_restart_uninstall(self):
        self.assertFalse(service.status()["installed"])
        first = service.install()
        self.assertTrue(first["running"] and first["installed"])
        self.assertEqual(first, service.install())
        self.popen.assert_called_once()
        args, kw = self.popen.call_args
        self.assertEqual(args[0][0], str(self.python))
        self.assertEqual(args[0][-5:], ["-m", "agent_mail", "team", "daemon", "--auto"])
        self.assertIn("-E", args[0])
        self.assertFalse(kw.get("shell"))
        self.assertEqual(kw["cwd"], service._workdir())
        self.assertNotEqual(kw["cwd"], Path.cwd())
        self.active = False
        self.assertTrue(service.install()["running"])
        self.assertEqual(self.popen.call_count, 2)
        self.assertFalse(service.uninstall()["running"])
        self.assertFalse(service.uninstall()["installed"])
        self.runtime.stop.assert_called_once()
        self.assertTrue(Path(first["log"]).exists())

    def test_leave_foreign_startup_item_untouched(self):
        self.shortcut.parent.mkdir()
        self.shortcut.write_bytes(b"unrelated")
        self.active = True
        for action in (service.install, service.uninstall):
            with self.assertRaises(ValidationError):
                action()
        self.assertEqual(self.shortcut.read_bytes(), b"unrelated")
        self.runtime.stop.assert_not_called()
        self.popen.assert_not_called()

    def test_launch_failure_does_not_register_login(self):
        self.popen.side_effect = None
        self.popen.return_value.poll.return_value = 1
        with self.assertRaisesRegex(ValidationError, "team-sync.log"):
            service.install()
        self.assertFalse(self.shortcut.exists())

    def test_missing_pythonw(self):
        self.python.unlink()
        with self.assertRaisesRegex(ValidationError, "pythonw"):
            service.install()
        self.assertFalse(self.shortcut.exists())
        self.popen.assert_not_called()

    def test_pythonw_streams(self):
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            service.background_log()
            try:
                print("空闲")
                print("sync error", file=sys.stderr)
            finally:
                sys.stdout.close()
        self.assertEqual(service._log().read_text(encoding="utf-8"), "空闲\nsync error\n")


def _hosted_windows():
    return (os.name == "nt" and sys.platform == "win32"
            and os.getenv("GITHUB_ACTIONS") == "true"
            and os.getenv("RUNNER_OS") == "Windows"
            and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted")


@unittest.skipUnless(_hosted_windows(), "requires a disposable GitHub-hosted Windows user")
class WindowsStartup(unittest.TestCase):
    def guarded(self, fn, *args):
        self.assertTrue(_hosted_windows())
        self.assertFalse(service.mb.config().exists())
        return fn(*args)

    def wait_running(self, expected):
        from agent_mail import team_runtime

        for _ in range(150):
            if team_runtime.running() == expected:
                return
            time.sleep(0.1)
        self.fail(f"Background process did not reach running={expected}")

    def test_real_startup(self):
        from agent_mail import team_runtime

        shortcut = self.guarded(service._shortcut)
        self.assertFalse(shortcut.exists())
        self.assertFalse(team_runtime.owner())
        try:
            result = self.guarded(service.install)
            self.assertTrue(result["installed"] and result["running"])
            self.assertTrue(shortcut.is_file())
            self.assertTrue(Path(result["log"]).exists())
            instance = team_runtime.owner()["instance"]
            self.assertTrue(self.guarded(service.install)["running"])
            self.assertEqual(team_runtime.owner()["instance"], instance)
            self.guarded(team_runtime.stop)
            self.wait_running(False)
            # Exercise the actual Shell link used at login, without logging out.
            self.guarded(os.startfile, str(shortcut))
            self.wait_running(True)
            self.assertNotEqual(team_runtime.owner()["instance"], instance)
            self.assertFalse(self.guarded(service.uninstall)["running"])
            self.assertFalse(shortcut.exists())
        finally:
            if shortcut.exists() or team_runtime.running():
                self.guarded(service.uninstall)


@unittest.skipIf(os.name == "nt", "requires a non-Windows platform")
class StartupGuard(unittest.TestCase):
    def test_real_installer_refuses_other_platforms(self):
        for action in (service.install, service.uninstall, service.status):
            with self.assertRaisesRegex(ValidationError, "native Windows"):
                action()
