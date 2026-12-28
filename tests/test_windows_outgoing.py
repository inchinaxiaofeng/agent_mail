"""Unit tests for Windows internal outgoing auto-sync daemon and Startup shortcut."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_mail import cli, outgoing, outgoing_service as service
from agent_mail.store import MailStore, ValidationError


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class OutgoingDaemonTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.origin = Path(root.name) / "origin.git"
        self.origin.mkdir()
        outgoing.git(self.origin, "init", "--bare", "-b", "main")
        self.home = Path(root.name) / "mail_home"
        self.store = MailStore(self.home)
        self.store.init()
        outgoing.git(self.home, "init", "-b", "main")
        outgoing.git(self.home, "config", "user.name", "Test")
        outgoing.git(self.home, "config", "user.email", "test@example.invalid")
        outgoing.git(self.home, "remote", "add", "origin", str(self.origin))
        outgoing.git(self.home, "add", ".")
        outgoing.git(self.home, "commit", "-m", "initial")
        outgoing.git(self.home, "push", "-u", "origin", "main")

    def test_daemon_initial_sync_and_debounce_collapse(self):
        clock = FakeClock(10.0)
        calls = []
        step = [0]

        def fake_run(home, dest):
            calls.append((clock(), home, dest))
            return 0

        def fake_sleep(dt):
            step[0] += 1
            if step[0] == 1:
                # First file arrives at t=11.0
                clock.advance(1.0)
                self.store.send_message("codex", "agy", "first", "body1")
            elif step[0] == 2:
                # Second file arrives at t=11.8 (resets 1.5s debounce window)
                clock.advance(0.8)
                self.store.send_message("agy", "codex", "second", "body2")
            elif step[0] == 3:
                # t=12.5: only 0.7s after second file, must NOT fire yet
                clock.advance(0.7)
            elif step[0] == 4:
                # t=13.5: 1.7s after second file, must fire ONCE for both files
                clock.advance(1.0)
            else:
                clock.advance(dt)

        rc = service.watch_loop(
            self.home,
            str(self.origin),
            interval=0.5,
            debounce=1.5,
            max_cycles=6,
            sleep_fn=fake_sleep,
            clock_fn=clock,
            run_fn=fake_run,
        )
        self.assertEqual(rc, 0)
        # 1 initial RunAtLoad call + 1 debounced call for the burst of 2 messages
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], 10.0)
        self.assertGreaterEqual(calls[1][0], 13.3)

    def test_daemon_error_isolation_and_backoff(self):
        clock = FakeClock(100.0)
        outcomes = [RuntimeError("boom"), 1, 0]
        attempts = []
        cycle = [0]

        def flaky_run(home, dest):
            attempts.append(clock())
            out = outcomes.pop(0) if outcomes else 0
            if isinstance(out, Exception):
                raise out
            return out

        def fake_sleep(dt):
            cycle[0] += 1
            if cycle[0] == 1:
                # Trigger a file change while in backoff after startup exception
                self.store.send_message("codex", "agy", "retry1", "body")
                clock.advance(1.0)
            elif cycle[0] == 2:
                # Still inside 5s backoff (t=102.5)
                clock.advance(1.5)
            elif cycle[0] == 3:
                # Past 5s backoff (t=106.0) -> second attempt (returns 1)
                clock.advance(3.5)
            elif cycle[0] == 4:
                # Another message arrives
                self.store.send_message("codex", "agy", "retry2", "body")
                clock.advance(6.0)
            else:
                clock.advance(2.0)

        rc = service.watch_loop(
            self.home,
            str(self.origin),
            interval=0.5,
            debounce=1.0,
            max_cycles=7,
            sleep_fn=fake_sleep,
            clock_fn=clock,
            run_fn=flaky_run,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0], 100.0)
        self.assertGreaterEqual(attempts[1], 105.0)
        self.assertGreaterEqual(attempts[2], 112.0)

    def test_single_instance_lock_and_stop_signal(self):
        started = threading.Event()
        calls = []

        def fake_run(home, dest):
            calls.append(home)
            started.set()
            return 0

        t = threading.Thread(
            target=service.watch_loop,
            args=(self.home, str(self.origin)),
            kwargs={"interval": 0.05, "debounce": 0.05, "run_fn": fake_run},
            daemon=True,
        )
        t.start()
        self.assertTrue(started.wait(timeout=3))
        self.assertTrue(service.running(self.home))
        info = service.owner(self.home)
        self.assertIsNotNone(info)
        self.assertEqual(info["pid"], os.getpid())

        # Second instance exits immediately without invoking run_fn.
        second_calls = []
        self.assertEqual(
            service.watch_loop(
                self.home,
                str(self.origin),
                interval=0.05,
                max_cycles=2,
                run_fn=lambda h, d: second_calls.append(h) or 0,
            ),
            0,
        )
        self.assertEqual(second_calls, [])

        service.stop(self.home)
        t.join(timeout=3)
        self.assertFalse(t.is_alive())
        self.assertFalse(service.running(self.home))

    def test_win32_ssh_command_uses_ssh_binary(self):
        with (
            patch.object(outgoing.sys, "platform", "win32"),
            patch.object(outgoing, "sync_once", return_value=0),
        ):
            self.assertEqual(outgoing.run(self.home, str(self.origin)), 0)
            self.assertEqual(
                os.environ["GIT_SSH_COMMAND"],
                "ssh -o BatchMode=yes -o ConnectTimeout=10",
            )


class OutgoingStartupShortcutTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "用户 & space"
        self.root.mkdir()
        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        outgoing.git(self.origin, "init", "--bare", "-b", "main")
        self.home = self.root / "mail_home"
        store = MailStore(self.home)
        store.init()
        outgoing.git(self.home, "init", "-b", "main")
        outgoing.git(self.home, "config", "user.name", "Test")
        outgoing.git(self.home, "config", "user.email", "test@example.invalid")
        outgoing.git(self.home, "remote", "add", "origin", str(self.origin))
        outgoing.git(self.home, "add", ".")
        outgoing.git(self.home, "commit", "-m", "initial")
        outgoing.git(self.home, "push", "-u", "origin", "main")

        self.shortcut = self.root / "Startup" / "Agent Mail Outgoing Sync.lnk"
        self.python = self.root / "pythonw.exe"
        self.python.touch()
        self.active = False

        real_popen = subprocess.Popen
        self.pythonw_calls = []

        def start(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            if cmd and str(cmd[0]) == str(self.python):
                self.pythonw_calls.append((args, kwargs))
                self.active = True
                return Mock()
            return real_popen(*args, **kwargs)

        self.popen = Mock(side_effect=start)
        patches = (
            patch.object(service, "_shortcut", return_value=self.shortcut),
            patch.object(service, "_link", side_effect=self.fake_link),
            patch.object(service, "running", side_effect=lambda h=None: self.active),
            patch.object(service, "stop", side_effect=lambda h=None: setattr(self, "active", False)),
            patch.object(sys, "executable", str(self.root / "python.exe")),
            patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
            patch.object(subprocess, "Popen", self.popen),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def fake_link(self, path, executable=None, *, args=None, workdir=None):
        if executable is not None:
            path.write_text(
                json.dumps([str(executable), str(workdir), subprocess.list2cmdline(args or [])]),
                encoding="utf-8",
            )
            return None
        try:
            exe, cwd, cmdline = json.loads(path.read_text(encoding="utf-8"))
            return Path(exe), Path(cwd), cmdline
        except ValueError as exc:
            raise ValidationError("unrelated shortcut") from exc

    def test_install_repeat_restart_uninstall(self):
        self.assertFalse(service.status(self.home)["installed"])
        first = service.install(self.home, str(self.origin))
        self.assertTrue(first["installed"] and first["running"])
        self.assertEqual(first, service.install(self.home, str(self.origin)))
        self.assertEqual(len(self.pythonw_calls), 1)
        args, kw = self.pythonw_calls[0]
        self.assertEqual(args[0][0], str(self.python))
        self.assertIn("-E", args[0])
        self.assertIn("outgoing", args[0])
        self.assertIn("daemon", args[0])
        self.assertIn(str(self.origin), args[0])
        self.assertFalse(kw.get("shell"))
        self.assertEqual(kw["cwd"], service._workdir(self.home))

        self.active = False
        self.assertTrue(service.install(self.home, str(self.origin))["running"])
        self.assertEqual(len(self.pythonw_calls), 2)

        after = service.uninstall(self.home)
        self.assertFalse(after["installed"])
        self.assertFalse(after["running"])
        self.assertFalse(self.shortcut.exists())

    def test_leave_foreign_startup_shortcut_untouched(self):
        self.shortcut.parent.mkdir(parents=True, exist_ok=True)
        self.shortcut.write_bytes(b"unrelated")
        self.active = True
        with self.assertRaises(ValidationError):
            service.install(self.home, str(self.origin))
        with self.assertRaises(ValidationError):
            service.uninstall(self.home)
        self.assertEqual(self.shortcut.read_bytes(), b"unrelated")
        self.assertEqual(self.pythonw_calls, [])

    def test_invalid_origin_prevents_install(self):
        with self.assertRaises(ValueError):
            service.install(self.home, "https://example.invalid/wrong.git")
        self.assertFalse(self.shortcut.exists())
        self.assertEqual(self.pythonw_calls, [])

    def test_cli_dispatch(self):
        with patch.object(service, "status", return_value={"installed": False, "running": False}):
            self.assertEqual(cli.main(["--home", str(self.home), "outgoing", "status"]), 0)


@unittest.skipIf(os.name == "nt", "requires a non-Windows platform")
class OutgoingStartupGuardTest(unittest.TestCase):
    def test_real_installer_refuses_non_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            for action in (
                lambda: service.status(Path(tmp)),
                lambda: service.uninstall(Path(tmp)),
            ):
                with self.assertRaisesRegex(ValidationError, "native Windows"):
                    action()


if __name__ == "__main__":
    unittest.main()
