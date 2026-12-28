"""Wave 4 tests: platform_compat, agy_events daemon/kqueue/lock, and web_reviews Agy rework."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import select
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from agent_mail import agy_desktop, desktop, mailbox_api, platform_compat, web_reviews
from agent_mail.store import MailStore
from tests import test_review_actions as actions

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "agent-mail" / "scripts"
AGY_EVENTS_SCRIPT = SCRIPTS_DIR / "agy_events.py"
AGY_GATE_SCRIPT = SCRIPTS_DIR / "agy_autopilot_gate.py"
PLIST_TEMPLATE = REPO_ROOT / "skills" / "agent-mail" / "references" / "local.agent-mail.agy-events.plist"


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


agy_events = _load_script("agy_events_wave4", AGY_EVENTS_SCRIPT)
agy_gate = _load_script("agy_autopilot_gate_wave4", AGY_GATE_SCRIPT)

AGY_ROUTER_SID = "00000000-0000-4000-8000-000000000040"
AGY_WORKER_SID = "00000000-0000-4000-8000-000000000041"


class PlatformCompatTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_file_lock_contention_and_release_posix(self) -> None:
        lock_file = self.root / "test.lock"
        with lock_file.open("a", encoding="utf-8") as fh1, lock_file.open(
            "a", encoding="utf-8"
        ) as fh2:
            self.assertTrue(platform_compat.try_lock_file(fh1))
            self.assertFalse(platform_compat.try_lock_file(fh2))
            platform_compat.unlock_file(fh1)
            self.assertTrue(platform_compat.try_lock_file(fh2))
            platform_compat.unlock_file(fh2)

    def test_file_lock_windows_simulation_with_and_without_msvcrt(self) -> None:
        lock_file = self.root / "win.lock"
        fake_msvcrt = SimpleNamespace(
            LK_NBLCK=2,
            LK_LOCK=1,
            LK_UNLCK=0,
            locking=MagicMock(),
        )
        with lock_file.open("a", encoding="utf-8") as fh:
            with patch.object(platform_compat.os, "name", "nt"), patch.object(
                platform_compat, "msvcrt", fake_msvcrt
            ):
                self.assertTrue(platform_compat.try_lock_file(fh))
                fake_msvcrt.locking.assert_called_with(fh.fileno(), 2, 1)
                platform_compat.unlock_file(fh)
                fake_msvcrt.locking.assert_called_with(fh.fileno(), 0, 1)

            # Contention / OSError returns False safely
            fake_msvcrt.locking.side_effect = OSError("locked")
            with patch.object(platform_compat.os, "name", "nt"), patch.object(
                platform_compat, "msvcrt", fake_msvcrt
            ):
                self.assertFalse(platform_compat.try_lock_file(fh))
                platform_compat.unlock_file(fh)  # must not raise

            # Missing msvcrt returns False safely
            with patch.object(platform_compat.os, "name", "nt"), patch.object(
                platform_compat, "msvcrt", None
            ):
                self.assertFalse(platform_compat.try_lock_file(fh))
                platform_compat.unlock_file(fh)

    def test_notify_desktop_noop_on_non_macos_and_windows(self) -> None:
        with patch.object(platform_compat.subprocess, "run") as mock_run:
            with patch.object(platform_compat.sys, "platform", "linux"):
                self.assertFalse(platform_compat.notify_desktop("Title", "Body"))
            with patch.object(platform_compat.os, "name", "nt"), patch.object(
                platform_compat.sys, "platform", "win32"
            ):
                self.assertFalse(platform_compat.notify_desktop("Title", "Body"))
            mock_run.assert_not_called()

    def test_default_agentapi_path_posix_and_windows(self) -> None:
        home = self.root / "fakehome"
        bin_dir = home / ".gemini" / "antigravity" / "bin"
        bin_dir.mkdir(parents=True)

        with patch.object(platform_compat.os, "name", "posix"):
            self.assertEqual(
                platform_compat.default_agentapi_path(home), bin_dir / "agentapi"
            )

        # Windows: neither exists -> defaults to agentapi.exe
        with patch.object(platform_compat.os, "name", "nt"):
            self.assertEqual(
                platform_compat.default_agentapi_path(home), bin_dir / "agentapi.exe"
            )

            # Windows: only plain `agentapi` exists -> falls back to `agentapi`
            plain = bin_dir / "agentapi"
            plain.write_text("stub", encoding="utf-8")
            self.assertEqual(platform_compat.default_agentapi_path(home), plain)

            # Windows: `agentapi.exe` exists -> prefers `agentapi.exe`
            exe = bin_dir / "agentapi.exe"
            exe.write_text("stub", encoding="utf-8")
            self.assertEqual(platform_compat.default_agentapi_path(home), exe)

    def test_pid_alive_posix_and_windows_simulation(self) -> None:
        self.assertTrue(platform_compat.pid_alive(os.getpid()))
        self.assertFalse(platform_compat.pid_alive(0))
        self.assertFalse(platform_compat.pid_alive(-5))
        self.assertFalse(platform_compat.pid_alive(True))  # type: ignore[arg-type]

        with patch.object(platform_compat.os, "name", "nt"):
            # Must never raise even without ctypes.windll on macOS
            self.assertTrue(platform_compat.pid_alive(os.getpid()))
            self.assertIsInstance(platform_compat.pid_alive(999999), bool)

    def test_directory_watcher_polling_fallback_on_windows_simulation(self) -> None:
        watch_dir = self.root / "messages"
        watch_dir.mkdir()
        target_file = watch_dir / "msg.json"
        with patch.object(platform_compat.os, "name", "nt"):
            with platform_compat.DirectoryWatcher([watch_dir], poll_interval=0.03) as watcher:
                self.assertEqual(watcher.backend, "poll")
                self.assertFalse(watcher.wait(0.08))

                def _writer() -> None:
                    time.sleep(0.04)
                    with open(str(target_file), "w", encoding="utf-8") as fh:
                        fh.write("{}")

                t = threading.Thread(target=_writer, daemon=True)
                t.start()
                self.assertTrue(watcher.wait(1.0))
                t.join(timeout=1.0)

    @unittest.skipUnless(hasattr(select, "kqueue"), "kqueue required")
    def test_directory_watcher_kqueue_detects_change(self) -> None:
        watch_dir = self.root / "kq_messages"
        watch_dir.mkdir()
        with platform_compat.DirectoryWatcher([watch_dir]) as watcher:
            self.assertEqual(watcher.backend, "kqueue")
            self.assertFalse(watcher.wait(0.06))

            def _writer() -> None:
                time.sleep(0.04)
                (watch_dir / "new.json").write_text("{}", encoding="utf-8")

            t = threading.Thread(target=_writer, daemon=True)
            t.start()
            self.assertTrue(watcher.wait(1.0))
            t.join(timeout=1.0)


class AgyEventsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "mail_home"
        self.state_dir = self.home / "tmp" / "agy-autopilot"
        self.store = MailStore(home=self.home)
        self.store.init()
        self._write_watch_local(consumer="agy-sidecar", enabled=True)

    def _write_watch_local(self, *, consumer: str, enabled: bool) -> None:
        cfg_path = self.home / "watch.local.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "agents": {
                        "agy": {
                            "consumer": consumer,
                            "adapter": "agy-desktop",
                            "enabled": enabled,
                            "unmatched_policy": "wait",
                        }
                    },
                    "sync_before_poll": False,
                }
            ),
            encoding="utf-8",
        )

    def test_once_mode_triggers_run_gate_with_as_user_false_by_default(self) -> None:
        # Register desktop worker & send a direct message
        core = desktop.Desktop(self.store, "agy")
        core.register(AGY_ROUTER_SID, self.root, role="router")
        core.register(AGY_WORKER_SID, self.root, repo="demo")
        self.store.send_message(
            "codex",
            ["agy"],
            "Demo question",
            "Please check",
            msg_type="question",
            repo="demo",
        )

        # Fake agentapi binary that records argv
        argv_log = self.root / "agentapi_argv.json"
        fake_bin = self.root / "fake_agentapi.py"
        fake_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(argv_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "print(json.dumps({'success': True, 'response': {}}))\n",
            encoding="utf-8",
        )
        fake_bin.chmod(0o755)

        captured_as_user = []

        def wrapped_gate(*args, **kwargs):
            captured_as_user.append(kwargs.get("as_user"))
            return agy_gate.run_gate(
                *args,
                state_checker=lambda cid: {"status": "idle", "conv_id": cid},
                **kwargs,
            )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_MAIL_AGY_AS_USER", None)
            self.assertFalse(agy_events.resolve_as_user(None))
            rc, result = agy_events.serve(
                self.store,
                "agy",
                self.state_dir,
                as_user=agy_events.resolve_as_user(None),
                agentapi_bin=str(fake_bin),
                once=True,
                gate_runner=wrapped_gate,
            )

        self.assertEqual(rc, 0)
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "dispatch")
        self.assertEqual(captured_as_user, [False])
        recorded_argv = json.loads(argv_log.read_text(encoding="utf-8"))
        self.assertEqual(recorded_argv[0], "send-message")
        self.assertNotIn("--as-user", recorded_argv)
        self.assertTrue(any(a.startswith("--title=") for a in recorded_argv))

        # Env override AGENT_MAIL_AGY_AS_USER=1 flips resolve_as_user to True
        with patch.dict(os.environ, {"AGENT_MAIL_AGY_AS_USER": "1"}):
            self.assertTrue(agy_events.resolve_as_user(None))

    def test_exclusive_lock_prevents_double_instance(self) -> None:
        lock_path = agy_events.default_lock_path(self.home, "agy")
        with agy_events.exclusive_lock(lock_path):
            with self.assertRaises(agy_events.LockError):
                agy_events.serve(
                    self.store,
                    "agy",
                    self.state_dir,
                    lock_path=lock_path,
                    once=True,
                )
            rc = agy_events.main(
                [
                    "--home",
                    str(self.home),
                    "--state-dir",
                    str(self.state_dir),
                    "--lock-file",
                    str(lock_path),
                    "--once",
                ]
            )
            self.assertEqual(rc, 1)

    def test_dual_consumer_conflict_in_watch_local_skips_gate(self) -> None:
        self._write_watch_local(consumer="watch", enabled=True)
        called = []

        def fake_gate(*args, **kwargs):
            called.append(True)
            return {"action": "noop", "exit_code": 0}

        rc, result = agy_events.serve(
            self.store,
            "agy",
            self.state_dir,
            once=True,
            gate_runner=fake_gate,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(result["action"], "consumer_conflict")
        self.assertEqual(called, [])

    def test_agy_wake_signal_triggers_immediate_daemon_cycle(self) -> None:
        cycles = []
        second_cycle = threading.Event()
        first_cycle = threading.Event()
        stop = agy_events._StopSignal()

        def fake_gate(*args, **kwargs):
            cycles.append(time.monotonic())
            if len(cycles) == 1:
                first_cycle.set()
            elif len(cycles) >= 2:
                second_cycle.set()
                stop.requested = True
            return {"action": "noop", "exit_code": 0}

        thread = threading.Thread(
            target=agy_events.serve,
            args=(self.store, "agy", self.state_dir),
            kwargs={
                "fallback_interval": 30.0,
                "debounce_seconds": 0.02,
                "poll_interval": 0.03,
                "once": False,
                "stop": stop,
                "gate_runner": fake_gate,
            },
            daemon=True,
        )
        thread.start()
        self.assertTrue(first_cycle.wait(timeout=2.0), "initial cycle did not run")

        # Touch agy.wake to trigger immediate wakeup well before the 30s fallback
        wake_path = agy_events.default_wake_path(self.home, "agy")
        t_touch = time.monotonic()
        wake_path.write_text("wake\n", encoding="utf-8")

        self.assertTrue(
            second_cycle.wait(timeout=2.0),
            "agy.wake did not trigger immediate daemon wakeup",
        )
        self.assertLess(cycles[1] - t_touch, 2.0)
        stop.requested = True
        thread.join(timeout=2.0)

    def test_launchagent_plist_template_and_renderer_valid(self) -> None:
        self.assertTrue(PLIST_TEMPLATE.is_file())
        tpl_data = plistlib.loads(PLIST_TEMPLATE.read_bytes())
        self.assertEqual(tpl_data["Label"], "local.agent-mail.agy-events")
        self.assertIn("agy_events.py", " ".join(tpl_data["ProgramArguments"]))

        rendered = agy_events.render_launchagent_plist(home=self.home)
        parsed = plistlib.loads(rendered)
        self.assertEqual(parsed["Label"], agy_events.LABEL)
        self.assertIn(str(self.home), parsed["ProgramArguments"])

    def test_run_cycle_serializes_on_shared_gate_lock_without_deadlock(self) -> None:
        import agy_autopilot_gate as gate

        self._write_watch_local(consumer="agy-sidecar", enabled=True)
        entered = threading.Event()
        done = threading.Event()
        result_box = []

        def worker() -> None:
            entered.set()
            res = agy_events.run_cycle(self.store, "agy", self.state_dir)
            result_box.append(res)
            done.set()

        with gate.gate_lock(self.state_dir):
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            self.assertTrue(entered.wait(timeout=1.0))
            self.assertFalse(done.wait(timeout=0.15), "run_cycle should wait on gate.lock")

        self.assertTrue(done.wait(timeout=3.0), "run_cycle did not finish after gate.lock release")
        t.join(timeout=1.0)
        self.assertEqual(len(result_box), 1)
        self.assertEqual(result_box[0]["exit_code"], 0)


class WebReviewsAgyReworkTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), AGENT_MAIL_HOME="")
        env.start()
        self.addCleanup(env.stop)
        self.store = MailStore()
        self.store.init()
        core = desktop.Desktop(self.store, "agy")
        core.register(AGY_ROUTER_SID, self.store.home, role="router")
        core.register(AGY_WORKER_SID, self.store.home)
        msg = self.store.send_message(
            "codex",
            ["agy"],
            "Agy Rework Check",
            "Untrusted body",
            msg_type="question",
        )
        assert core.reserve(msg, core.route(msg))
        assert core.finish(msg["id"], "delivered")
        self.server = SimpleNamespace(store=self.store)

    def post(self, body):
        return mailbox_api.request(self.server, body, "POST")

    def test_agy_review_preview_can_rework_and_review_confirm_rework_dispatches(self) -> None:
        prompts = []

        def fake_send(sid, prompt, **kwargs):
            self.assertEqual(sid, AGY_WORKER_SID)
            self.assertTrue(kwargs["ready"]())
            prompts.append(prompt)
            return {
                "status": "completed",
                "turn_id": f"step-{len(prompts)}",
                "final_text": "【核对结果】\n已核对完成。\n【回信草稿】\n收到。",
            }

        with patch.object(agy_desktop, "send_message", side_effect=fake_send):
            self.post(actions.assign(self.store))
            assigned = actions.wait(self.store)

        self.assertEqual((assigned["state"], assigned["has_result"]), ("assigned", True))
        preview = self.post(dict(actions.fields(assigned), action="review-preview"))
        self.assertTrue(preview["can_rework"])

        with patch.object(agy_desktop, "send_message", side_effect=fake_send):
            resp = self.post(
                dict(
                    actions.fields(assigned),
                    action="review-confirm",
                    decision="open",
                    rework=True,
                    note="请核实版本号",
                )
            )
            self.assertEqual(resp["state"], "assigning")
            reworked = actions.wait(self.store)

        self.assertEqual((reworked["state"], reworked["turn_id"]), ("assigned", "step-2"))
        self.assertEqual(len(prompts), 2)
        self.assertIn("本人打回复核", prompts[1])
        self.assertIn("请核实版本号", prompts[1])


if __name__ == "__main__":
    unittest.main()
