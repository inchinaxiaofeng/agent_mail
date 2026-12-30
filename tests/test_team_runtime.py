"""No network, login or real mailbox state is needed for daemon lifecycle tests."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_mail import team_client as client, team_runtime as runtime


class BackgroundSync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="amail 自动 ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        env = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(Path.home(), self.home)

    def test_live_lock_and_safe_stop(self):
        with runtime.lease(True, []) as done:
            self.assertTrue(runtime.running())
            with self.assertRaisesRegex(client.mb.ValidationError, "already running"):
                with runtime.lease(True, []):
                    self.fail()
            self.assertFalse(done())
            runtime.stop()
            self.assertTrue(done())
        with runtime.lease(False, ["dev"]) as done:
            self.assertFalse(runtime.running())
            runtime.stop()
            self.assertFalse(done())
        with runtime.lease(True, []) as done:
            self.assertFalse(done())
        self.assertFalse(runtime.owner())

    @unittest.skipUnless(hasattr(client.select, "kqueue"), "requires directory events")
    @patch.dict(os.environ, AMAIL_HUB_REPO="")
    def test_stop_between_loop_check_and_subscribe(self):
        # An idle daemon may otherwise miss the only wakeup for 180 seconds.
        sleeps = []

        class Queue:
            def __init__(self):
                runtime.stop()

            def control(self, changes, count, timeout):
                if changes is None:
                    sleeps.append(timeout)
                return []

            def close(self):
                pass

        with runtime.lease(True, []) as stopping, patch.object(client, "select") as events:
            events.kqueue = Queue
            client.run(auto=True, stopping=stopping)
            self.assertTrue(stopping())
            self.assertEqual(sleeps, [])

    def test_stop_replaces_stale_marker_to_notify_directory_watcher(self):
        with runtime.lease(True, []) as stopping:
            marker = runtime._dir() / "stop"
            marker.write_text("previous", encoding="ascii")
            with patch.object(runtime.os, "replace", wraps=os.replace) as replace:
                runtime.stop()
            self.assertTrue(stopping())
            self.assertEqual(replace.call_count, 1)
            self.assertEqual(Path(replace.call_args.args[1]), marker)

    def test_child_daemon_without_account(self):
        args = [sys.executable, "-B", "-X", "utf8", "-m", "agent_mail", "team", "daemon", "--auto"]
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                for _ in range(100):
                    if runtime.running() or child.poll() is not None:
                        break
                    time.sleep(0.1)
                self.assertTrue(runtime.running())
                second = subprocess.run(args, capture_output=True, timeout=10)
                self.assertNotEqual(second.returncode, 0)
                self.assertTrue(runtime.running())
                runtime.stop()
                out, err = child.communicate(timeout=12)
                self.assertEqual(child.returncode, 0, (out, err))
                self.assertFalse(runtime.running())
                self.assertFalse((self.home / ".agent_mail_stores").exists())
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)

    def test_dynamic_auto_sync_selection(self):
        step = 0
        box = dict(alias="work", repository="org/repo", enabled=True, me="human@alice", autosync=True,
                   store_id="A" * 26, observe=True)
        def entries():
            if not step:
                return {}
            return {"work": dict(box, autosync=(step == 1))}
        def tick(*args, **kwargs):
            nonlocal step
            self.assertTrue(kwargs["managed"])
            step += 1
        with patch.object(client.mb, "entries", entries), patch.object(client.mb, "open_box"), \
                patch.object(client, "_wait_live", tick), patch.object(client, "_delay", return_value=0), \
                patch.object(client.Exchange, "retry_at", return_value=0), \
                patch.object(client, "_refresh_remote", return_value={"received": 0}) as remote, \
                patch.object(client, "_route_verified") as route, \
                patch("agent_mail.room_live.Scheduler.tick") as room:
            client.run(auto=True, stopping=lambda: step >= 3)
            remote.assert_called_once_with("work")
            route.assert_not_called()
            room.assert_not_called()

    def test_pausing_while_fetching_prevents_queued_wake(self):
        box = dict(alias="work", repository="org/repo", enabled=True, me="human@alice",
                   autosync=True, store_id="A" * 26, observe=False)
        done = False
        def wait(*args, **kwargs):
            nonlocal done
            done = True

        def fetching(alias):
            box["autosync"] = False
            return {"received": 1}

        with patch.object(client.mb, "entries", side_effect=lambda: {"work": box.copy()}), \
                patch.object(client.mb, "open_box"), patch.object(client, "_delay", return_value=0), \
                patch.object(client.Exchange, "retry_at", return_value=0), \
                patch.object(client, "_refresh_remote", side_effect=fetching) as remote, \
                patch.object(client, "_route_verified") as route, patch("builtins.print"), \
                patch.object(client, "_wait_live", wait):
            client.run(auto=True, stopping=lambda: done)
            remote.assert_called_once_with("work")
            route.assert_not_called()

    def test_status_separates_binding_from_sync(self):
        box = dict(alias="team", store_id="B"*26, enabled=True, autosync=True,
                   codex_router={"identity": "codex@alice", "router": "private"})
        tmp = client.mb.location(box["store_id"]) / "tmp"
        tmp.mkdir(parents=True)
        (tmp / "last-sync.json").write_text('{"checked_at":123}', encoding="utf-8")
        with runtime.lease(True, []):
            record = runtime.describe(box, runtime.owner())
            self.assertTrue(record["watching"])
            self.assertEqual(record["last_sync"], 123)
            self.assertEqual(record["desktop"], "codex@alice")
            self.assertEqual(record["routers"], {"codex": "codex@alice"})
            self.assertNotIn("private", json.dumps(record))
            self.assertFalse(runtime.describe(dict(box, autosync=False), runtime.owner())["watching"])
        self.assertFalse(runtime.describe(box, runtime.owner())["watching"])

    def test_router_status_is_per_identity_and_redacts_private_bindings(self):
        box = dict(alias="team", store_id="A"*26,
                   agy_router={"identity": "agy@alice", "router": "private-agy"})
        agy = runtime.describe(box, None)
        self.assertIsNone(agy["desktop"])
        self.assertEqual(agy["routers"], {"agy": "agy@alice"})
        box["codex_router"] = {"identity": "codex@alice", "router": "private-codex"}
        both = runtime.describe(box, None)
        self.assertEqual(both["desktop"], "codex@alice")
        self.assertEqual(both["routers"], {"codex": "codex@alice", "agy": "agy@alice"})
        self.assertNotIn("private", json.dumps(both))
        observer = runtime.describe(dict(box, observe=True), None)
        self.assertEqual(observer["routers"], {})
        self.assertIsNone(observer["desktop"])

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_never_replace_job_in_another_home(self):
        from agent_mail import posix_service
        with patch.object(sys, "platform", "darwin"), patch.object(subprocess, "run") as runner:
            with self.assertRaisesRegex(client.mb.ValidationError, "desktop account"):
                posix_service.install()
            runner.assert_not_called()
            with patch.object(posix_service, "_real_home", return_value=self.home):
                runner.return_value.returncode = 0
                runner.return_value.stdout = "path = /different/login.plist\nstate = running"
                with self.assertRaisesRegex(client.mb.ValidationError, "preserved"):
                    posix_service.install()
                self.assertTrue(all(c.args[0][1] == "print" for c in runner.call_args_list))

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_login_job_preserves_existing_config(self):
        from agent_mail import posix_service
        for platform in ("darwin", "linux"):
            with patch.object(sys, "platform", platform):
                p = posix_service._path()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(posix_service._definition())
                self.assertTrue(posix_service._managed(p))
                p.write_bytes(b"<plist><dict/></plist>")
                for action in [posix_service.install, posix_service.uninstall]:
                    with self.assertRaises(client.mb.ValidationError):
                        action()
                self.assertEqual(p.read_bytes(), b"<plist><dict/></plist>")
