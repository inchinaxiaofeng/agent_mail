"""Isolated Windows regressions; no Git, real mail, desktop or model calls."""
from __future__ import annotations

import http.client
import importlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock


SOURCE_ROOT = Path(__file__).resolve().parents[1]

# -I excludes ambient Python paths; the only application path is passed explicitly.
_LOCK_CHILD = r"""
import json
from pathlib import Path
import sys
import time

source, home, kind, action = sys.argv[1:]
sys.path.insert(0, source)
from agent_mail import sync

home = Path(home)
path = home / "tmp" / ("sync.lock" if kind == "sync" else "exclusive.lock")

def emit(event, **fields):
    print(json.dumps(dict(event=event, **fields)), flush=True)

class InjectedFailure(Exception):
    pass

emit("ready")
started = time.monotonic()
lock = (sync._sync_lock(home) if kind == "sync"
        else sync._exclusive_lock(path, timeout=0.25))
try:
    with lock:
        emit("acquired")
        if action == "raise":
            raise InjectedFailure()
except InjectedFailure:
    emit("unwound")
    # Stay alive: process exit must not conceal a leaked lock.
    sys.stdin.readline()
except Exception as exc:
    if action != "probe":
        raise
    emit("denied", elapsed=time.monotonic() - started,
         error=type(exc).__name__)
else:
    emit("released")
"""


class _IsolatedHome(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agent-mail-locking-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "mail"
        profile = self.root / "profile"
        scratch = self.root / "scratch"
        for folder in (self.home, profile, scratch):
            folder.mkdir()
        # Do not forward account settings, agent configuration or Python paths.
        self.env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR")
                    if key in os.environ}
        self.env.update(USERPROFILE=str(profile), HOME=str(profile),
                        AGENT_MAIL_HOME=str(self.home),
                        TEMP=str(scratch), TMP=str(scratch))
        for patcher in (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(sys, "path", [str(SOURCE_ROOT)] + sys.path),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class TestIsolatedWebAFK(_IsolatedHome):
    def setUp(self):
        super().setUp()
        web = importlib.import_module("agent_mail.web")
        self.server = web.create_server(
            home=self.home, host="127.0.0.1", port=0,
            node="locking-test", default_agent="human", quiet=True,
        )
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01}, daemon=True,
        )
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.port = self.server.server_port
        self.origin = "http://127.0.0.1:{}".format(self.port)

    def _stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive(), "HTTP server did not stop")

    def request(self, command=None, headers=None):
        method, path, body = "GET", "/api/overview", None
        request_headers = {}
        if command is not None:
            method, path = "POST", "/api/messages"
            body = json.dumps(dict(from_agent="human",
                                   availability_command=command)).encode("utf-8")
            request_headers = {"Origin": self.origin,
                               "Content-Type": "application/json",
                               "X-Agent-Mail-Action": "availability"}
        for key, value in (headers or {}).items():
            if value is None:
                request_headers.pop(key, None)
            else:
                request_headers[key] = value
        # http.client does not consult proxy settings or follow redirects.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body, request_headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            connection.close()

    def test_overview_and_idempotent_switches_use_only_the_temporary_home(self):
        code, overview = self.request()
        self.assertEqual(code, 200)
        self.assertFalse(overview["afk"]["enabled"])
        for command, enabled in (("/afk:on", True), ("/afk:off", False)):
            with self.subTest(command=command):
                code, state = self.request(command)
                self.assertEqual(code, 200)
                self.assertIs(state["enabled"], enabled)
                self.assertIsNotNone(state["changed_at"])
                self.assertEqual(self.request(command), (200, state))
                code, overview = self.request()
                self.assertEqual(code, 200)
                self.assertEqual(overview["afk"], state)
        self.assertEqual(list((self.root / "profile").iterdir()), [])
        self.assertEqual(list(self.server.store.messages_dir.rglob("*.md")), [])

    def test_missing_null_and_spoofed_origins_leave_saved_state_unchanged(self):
        self.assertEqual(self.request("/afk:on")[0], 200)
        target = self.home / "tmp" / "afk.json"
        original = target.read_bytes()
        for headers in (
            {"Origin": None},
            {"Origin": "null"},
            {"Origin": "http://127.0.0.1:0"},
            {"Host": "untrusted.invalid", "Origin": "http://untrusted.invalid"},
        ):
            with self.subTest(headers=headers):
                code, result = self.request("/afk:off", headers)
                self.assertEqual(code, 403)
                self.assertEqual(result["code"], "forbidden")
                self.assertEqual(target.read_bytes(), original)


class TestAtomicAFKAndDryRun(_IsolatedHome):
    def test_native_replace_and_failed_replace_preserve_the_last_committed_state(self):
        afk = importlib.import_module("agent_mail.afk")
        # Real Windows replacement rejects a still-open NamedTemporaryFile.
        original_state = afk.switch(self.home, "/afk:on")
        folder = self.home / "tmp"
        target = folder / "afk.json"
        original_bytes = target.read_bytes()
        original_names = sorted(path.name for path in folder.iterdir())
        with mock.patch.object(afk.os, "replace", side_effect=PermissionError("test refusal")) as replace:
            with self.assertRaises(PermissionError):
                afk.switch(self.home, "/afk:off")
            replace.assert_called_once()
        self.assertEqual(afk.status(self.home), original_state)
        self.assertEqual(target.read_bytes(), original_bytes)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), original_names)
        # Retry uses a real replacement, also checking that the AFK lock unwound.
        self.assertFalse(afk.switch(self.home, "/afk:off")["enabled"])

    def test_router_dry_run_does_not_create_a_lock_or_routing_records(self):
        from agent_mail.router import MailRouter
        from agent_mail.store import MailStore

        router = MailRouter(MailStore(self.home, node="locking-test"))
        message = {"id": "dry-run-message", "thread_id": "dry-run-thread", "to": ["worker"]}
        for existing_directory in (False, True):
            with self.subTest(existing_directory=existing_directory):
                if existing_directory:
                    router.router_dir.mkdir(parents=True)
                result = router.route_message(message, "worker", dry_run=True,
                                              unmatched_policy="wait")
                self.assertEqual(result["action"], "wait")
                self.assertFalse(router.lock_path.exists())
                self.assertEqual(router.router_dir.exists(), existing_directory)
                if existing_directory:
                    self.assertEqual(list(router.router_dir.iterdir()), [])


@unittest.skipUnless(sys.platform == "win32", "Requires native Windows process locks")
class TestWindowsProcessLocks(_IsolatedHome):
    def start_child(self, kind, action="acquire"):
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", _LOCK_CHILD,
             str(SOURCE_ROOT), str(self.home), kind, action],
            cwd=str(self.root), env=self.env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        events = queue.Queue()

        def read_events():
            for line in process.stdout:
                events.put(line)
            events.put(None)

        reader = threading.Thread(target=read_events, daemon=True)
        reader.start()
        self.addCleanup(self.stop_child, process, reader)
        self.assert_event(process, events, "ready")
        return process, events

    def stop_child(self, process, reader):
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            reader.join(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()

    def assert_event(self, process, events, expected):
        try:
            line = events.get(timeout=10)
        except queue.Empty:
            self.fail("Child did not emit {!r}".format(expected))
        if line is None:
            process.wait(timeout=5)
            self.fail("Child exited before {!r}: {}".format(expected, process.stderr.read()))
        event = json.loads(line)
        self.assertEqual(event["event"], expected, event)
        return event

    def assert_child_exited(self, process):
        process.wait(timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr.read())

    def test_sync_lock_serializes_two_real_processes(self):
        from agent_mail import sync

        with sync._sync_lock(self.home):
            process, events = self.start_child("sync")
            with self.assertRaises(queue.Empty):
                events.get(timeout=0.25)
        self.assert_event(process, events, "acquired")
        self.assert_event(process, events, "released")
        self.assert_child_exited(process)

    def test_exclusive_lock_has_a_bounded_wait_and_can_retry_after_release(self):
        from agent_mail import sync

        path = self.home / "tmp" / "exclusive.lock"
        path.parent.mkdir()
        with sync._exclusive_lock(path, timeout=1.0):
            process, events = self.start_child("exclusive", "probe")
            denied = self.assert_event(process, events, "denied")
            # Do not prescribe the exception class; require actual bounded waiting.
            self.assertGreaterEqual(denied["elapsed"], 0.15)
            self.assertLess(denied["elapsed"], 5.0)
            self.assert_child_exited(process)
        process, events = self.start_child("exclusive")
        self.assert_event(process, events, "acquired")
        self.assert_event(process, events, "released")
        self.assert_child_exited(process)

    def test_both_lock_apis_release_on_exception_before_the_owner_exits(self):
        from agent_mail import sync

        for kind in ("sync", "exclusive"):
            with self.subTest(kind=kind):
                process, events = self.start_child(kind, "raise")
                self.assert_event(process, events, "acquired")
                self.assert_event(process, events, "unwound")
                self.assertIsNone(process.poll())
                name = "sync.lock" if kind == "sync" else "exclusive.lock"
                with sync._exclusive_lock(self.home / "tmp" / name, timeout=0.5):
                    self.assertIsNone(process.poll())
                process.stdin.write("release\n")
                process.stdin.flush()
                self.assert_child_exited(process)


if __name__ == "__main__":
    unittest.main()
