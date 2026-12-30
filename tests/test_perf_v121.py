"""Unit tests for v1.21.1 backend caching, daemon throttling, quiet web logs, and deps."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import MagicMock, patch

from agent_mail import mailboxes as mb
from agent_mail import store as store_mod
from agent_mail import team_client, team_delivery as td, web
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.ids import generate_id
from agent_mail.store import ExternalStore, MailStore
from agent_mail.sync import init_git_sync, sync_store

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "agent-mail" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestMessageParseCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = MailStore(home=Path(self._tmp.name) / "mail", node="test-node")
        self.store.init()
        store_mod.clear_message_cache()
        self.addCleanup(store_mod.clear_message_cache)

    def test_cache_hit_and_mutation_isolation(self) -> None:
        sent = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            subject="Cache test",
            body="hello cache",
        )
        msg_path = next(self.store.messages_dir.glob(f"{sent['id']}_*.md"))

        with patch.object(
            store_mod, "parse_frontmatter", wraps=store_mod.parse_frontmatter
        ) as spy:
            first = self.store._load_message_file(msg_path)
            self.assertEqual(spy.call_count, 1)

            # Mutate returned Message aggressively
            first.to.append("polluted")
            first.refs.append("polluted-ref")
            first.subject = "mutated"

            second = self.store._load_message_file(msg_path)
            self.assertEqual(spy.call_count, 1, "Expected cache hit on unchanged file")
            self.assertEqual(second.to, ["agy"])
            self.assertEqual(second.refs, [])
            self.assertEqual(second.subject, "Cache test")

    def test_cache_invalidation_on_modify_and_delete(self) -> None:
        sent = self.store.send_message(
            from_agent="codex",
            to=["agy"],
            subject="Original",
            body="v1",
        )
        msg_path = next(self.store.messages_dir.glob(f"{sent['id']}_*.md"))
        first = self.store._load_message_file(msg_path)
        self.assertEqual(first.body.strip(), "v1")

        # Modify file on disk
        updated_text = msg_path.read_text(encoding="utf-8").replace("v1", "v2-updated")
        msg_path.write_text(updated_text, encoding="utf-8")
        second = self.store._load_message_file(msg_path)
        self.assertEqual(second.body.strip(), "v2-updated")

        # Delete file on disk
        msg_path.unlink()
        self.assertEqual(list(self.store._iter_message_files()), [])
        with self.assertRaises(FileNotFoundError):
            self.store._load_message_file(msg_path)


class TestVerifiedInboxCache(unittest.TestCase):
    AGENT = "rtl-check_1@alice"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.boxes = {}
        for override in (
            patch.dict(os.environ, HOME=str(self.root), AGENT_MAIL_HOME=""),
            patch.object(mb, "get", side_effect=self.boxes.__getitem__),
            patch.object(mb, "entries", return_value=self.boxes),
        ):
            override.start()
            self.addCleanup(override.stop)
        td.clear_verified_inbox_cache()
        self.addCleanup(td.clear_verified_inbox_cache)

        box = self.boxes["de"] = dict(
            alias="de",
            me="human@alice",
            store_id=generate_id(),
            local_agents=[self.AGENT],
            enabled=True,
        )
        self.box = box
        self.store = ExternalStore(mb.location(box["store_id"]))
        self.store.init()
        self.store.mailbox = box

    def _deliver(self, target: str = AGENT, body: str = "secret body") -> tuple[str, Path]:
        mid = generate_id()
        meta = {
            "from": "review@bob",
            "to": [target],
            "id": mid,
            "type": "question",
            "subject": "Verified mail",
            "thread_id": mid,
            "created_at": "2026-12-24T00:00:00Z",
            "refs": [td.PUBLIC + "test-key", td.SIGNATURE + "test-signature"],
        }
        data = dump_frontmatter(meta, body).encode()
        path = self.store.messages_dir / f"{mid}_review-bob_question.md"
        path.write_bytes(data)
        anchor = self.store.tmp_dir / "verified.json"
        verified = (
            json.loads(anchor.read_text(encoding="utf-8"))
            if anchor.exists()
            else {"files": {}, "keys": {"bob": "test-key"}}
        )
        verified["files"]["messages/" + path.name] = hashlib.sha1(
            b"blob " + str(len(data)).encode() + b"\0" + data
        ).hexdigest()
        self.store._atomic_write_json(anchor, verified)
        return mid, path

    def test_verified_inbox_cache_hit_and_tamper_invalidation(self) -> None:
        mid, path = self._deliver()

        with patch.object(
            td, "parse_frontmatter", wraps=td.parse_frontmatter
        ) as spy_parse:
            snap1 = td.VerifiedInbox(self.store)
            self.assertIn(mid, snap1.messages)
            self.assertEqual(spy_parse.call_count, 1)

            # Second load with no disk changes hits cache (0 frontmatter parses)
            snap2 = td.VerifiedInbox(self.store, identity=self.AGENT)
            self.assertIn(mid, snap2.messages)
            self.assertEqual(spy_parse.call_count, 1)
            self.assertTrue(snap2.unchanged(mid))

            # Tamper with file on disk (same size, different byte, bump mtime_ns)
            raw = path.read_bytes()
            tampered = raw.replace(b"secret body", b"SECRET BODY")
            self.assertEqual(len(tampered), len(raw))
            path.write_bytes(tampered)
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

            # Cache must invalidate and reject tampered message
            snap3 = td.VerifiedInbox(self.store)
            self.assertNotIn(mid, snap3.messages)
            self.assertFalse(snap2.unchanged(mid))

    def test_verified_inbox_cache_invalidation_on_add_and_delete(self) -> None:
        mid1, path1 = self._deliver(body="first")
        snap1 = td.VerifiedInbox(self.store)
        self.assertEqual(set(snap1.messages), {mid1})

        mid2, _path2 = self._deliver(body="second")
        snap2 = td.VerifiedInbox(self.store)
        self.assertEqual(set(snap2.messages), {mid1, mid2})

        path1.unlink()
        snap3 = td.VerifiedInbox(self.store)
        self.assertEqual(set(snap3.messages), {mid2})


class TestWebGitStatusOverviewAndQuietLogs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        web.clear_git_status_cache()
        self.addCleanup(web.clear_git_status_cache)

    def test_git_status_single_fork_and_ttl_cache(self) -> None:
        repo = self.root / "repo_a"
        bare = self.root / "remote_a.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        store = MailStore(home=repo, node="node-a")
        store.init()
        init_git_sync(home=repo, remote_url=str(bare), branch="main")
        store.send_message(from_agent="codex", to=["human"], subject="Dirty", body="hi")

        with patch.object(web.subprocess, "run", wraps=web.subprocess.run) as spy_run:
            first = web._get_git_status(repo)
            self.assertEqual(spy_run.call_count, 1, "Expected at most 1 git fork")
            self.assertTrue(first["is_repo"])
            self.assertEqual(first["remote"], str(bare))
            self.assertEqual(first["branch"], "main")
            self.assertTrue(first["dirty"])

            # Second call within TTL makes 0 git forks
            second = web._get_git_status(repo)
            self.assertEqual(spy_run.call_count, 1)
            self.assertEqual(second, first)

        # Syncing invalidates git status cache immediately
        sync_store(home=repo, node="node-a")
        after = web._get_git_status(repo)
        self.assertFalse(after["dirty"])
        self.assertTrue(after["commit"])

    def test_overview_cache_hit_isolation_and_invalidation(self) -> None:
        store = MailStore(home=self.root / "overview_store", node="node-ov")
        store.init()
        api = web.AgentMailWebAPI(store=store, default_agent="human")

        with patch.object(store, "_iter_messages", wraps=store._iter_messages) as spy_iter:
            ov1 = api.get_overview(agent="human")
            self.assertEqual(spy_iter.call_count, 1)
            ov1["counts"]["unread"] = 9999  # mutate returned dict

            ov2 = api.get_overview(agent="human")
            self.assertEqual(spy_iter.call_count, 1, "Expected overview cache hit")
            self.assertEqual(ov2["counts"]["unread"], 0)

            # Sending a message updates revision and invalidates overview cache
            store.send_message(from_agent="codex", to=["human"], subject="New", body="ping")
            ov3 = api.get_overview(agent="human")
            self.assertEqual(spy_iter.call_count, 2)
            self.assertEqual(ov3["counts"]["unread"], 1)

    def test_quiet_access_log_behavior(self) -> None:
        store = MailStore(home=self.root / "log_store", node="node-log")
        store.init()

        def make_handler(*, quiet: bool, access_log: bool | None) -> web.AgentMailRequestHandler:
            srv = MagicMock()
            srv.quiet = quiet
            srv.access_log = web._env_access_log_enabled() if access_log is None else access_log
            handler = web.AgentMailRequestHandler.__new__(web.AgentMailRequestHandler)
            handler.server = srv
            handler.client_address = ("127.0.0.1", 12345)
            handler.log_date_time_string = lambda: "now"
            return handler

        # Default: 2xx/3xx silenced, 4xx/5xx logged
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AMAIL_WEB_ACCESS_LOG", None)
            h = make_handler(quiet=False, access_log=None)
            buf = io.StringIO()
            with patch.object(sys, "stderr", buf):
                h.log_message('"%s" %s %s', "GET /api/overview HTTP/1.1", "200", "-")
                h.log_message('"%s" %s %s', "GET /static/app.js HTTP/1.1", "304", "-")
                self.assertEqual(buf.getvalue(), "")
                h.log_message('"%s" %s %s', "GET /api/missing HTTP/1.1", "404", "-")
                self.assertIn("404", buf.getvalue())

        # Env AMAIL_WEB_ACCESS_LOG=1 enables 2xx logging
        with patch.dict(os.environ, {"AMAIL_WEB_ACCESS_LOG": "1"}):
            h_env = make_handler(quiet=False, access_log=None)
            buf = io.StringIO()
            with patch.object(sys, "stderr", buf):
                h_env.log_message('"%s" %s %s', "GET /api/overview HTTP/1.1", "200", "-")
                self.assertIn("200", buf.getvalue())

        # quiet=True silences everything including 500
        h_quiet = make_handler(quiet=True, access_log=True)
        buf = io.StringIO()
        with patch.object(sys, "stderr", buf):
            h_quiet.log_message('"%s" %s %s', "GET /boom HTTP/1.1", "500", "-")
            self.assertEqual(buf.getvalue(), "")


class TestDaemonThrottlingAndDeps(unittest.TestCase):
    def test_live_interval_idle_is_60s_and_active_is_5s(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            box = {"alias": "team", "store_id": "A" * 26}
            now = 1_000_000.0
            with patch.object(team_client, "token_configured", return_value=True):
                # Idle (no recent marker or verified.json) -> 60s
                self.assertEqual(team_client._live_interval(box, tmp, now, 180), 60)

                # Recent verified.json -> 5s
                anchor = tmp / "verified.json"
                anchor.write_text("{}", encoding="utf-8")
                os.utime(anchor, (now - 10, now - 10))
                self.assertEqual(team_client._live_interval(box, tmp, now, 180), 5)

                # Stale verified.json (> 180s) -> 60s
                os.utime(anchor, (now - 300, now - 300))
                self.assertEqual(team_client._live_interval(box, tmp, now, 180), 60)

    def test_wait_live_managed_no_longer_clamps_to_3s(self) -> None:
        recorded_timeouts: list[float] = []

        class FakeKqueue:
            def control(self, changelist, max_events, timeout=None):
                if changelist is None:
                    recorded_timeouts.append(timeout)
                return []

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir).resolve()
            with patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}), \
                    patch.object(team_client.select, "kqueue", FakeKqueue, create=True), \
                    patch.object(team_client.select, "kevent", lambda *a, **kw: None, create=True):
                backoff = team_client._SyncBackoff()
                local_backoff = team_client._SyncBackoff()
                team_client._wait_live(
                    selected={},
                    live=frozenset(),
                    interval=180,
                    backoff=backoff,
                    local_backoff=local_backoff,
                    managed=True,
                )
        self.assertEqual(recorded_timeouts, [180])

    def test_agy_events_default_fallback_interval_is_300s(self) -> None:
        import agy_events

        self.assertEqual(agy_events.DEFAULT_FALLBACK_INTERVAL, 300.0)
        args = agy_events.build_parser().parse_args([])
        self.assertEqual(args.fallback_interval, 300.0)

        rendered = plistlib.loads(agy_events.render_launchagent_plist())
        prog_args = rendered["ProgramArguments"]
        idx = prog_args.index("--fallback-interval")
        self.assertEqual(prog_args[idx + 1], "300")

    def test_pyproject_includes_cryptography_in_desktop_extra(self) -> None:
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        desktop_deps = data["project"]["optional-dependencies"]["desktop"]
        self.assertTrue(
            any(dep.startswith("cryptography") for dep in desktop_deps),
            f"Expected cryptography in desktop optional dependencies, got {desktop_deps}",
        )


if __name__ == "__main__":
    unittest.main()
