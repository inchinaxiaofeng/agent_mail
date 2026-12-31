"""Track 3 regression tests: SNR filtering, burst coalescing, JSON self-healing, SQLite retry."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_mail import (
    afk,
    exchange,
    mailbox_api,
    mailboxes as mb,
    publish,
    room_router,
    team,
    team_client,
    team_delivery as td,
    team_runtime,
    web,
    web_reviews,
)
from agent_mail.frontmatter import dump_frontmatter
from agent_mail.ids import generate_id
from agent_mail.models import Message, is_receipt_text, utc_now_iso
from agent_mail.platform_compat import (
    atomic_write_text,
    connect_sqlite,
    read_json_safe,
    read_json_strict,
)
from agent_mail.store import MailStore, ValidationError
from agent_mail.watch import MailWatcher, default_watch_config
from agent_mail.web import AgentMailWebAPI, AgentMailWebServer, _mail_counts, mark_all_read


def _inject_msg(
    store: MailStore,
    *,
    from_agent: str,
    to: list[str],
    subject: str,
    body: str,
    msg_type: str = "note",
    refs: list[str] | None = None,
    thread_id: str | None = None,
    reply_to: str | None = None,
    expects_reply: bool = False,
    priority: str = "normal",
    msg_id: str | None = None,
) -> Message:
    mid = msg_id or generate_id()
    msg = Message(
        id=mid,
        thread_id=thread_id or mid,
        reply_to=reply_to,
        from_agent=from_agent,
        to=list(to),
        cc=[],
        type=msg_type,
        priority=priority,
        subject=subject,
        body=body,
        expects_reply=expects_reply,
        created_at=utc_now_iso(),
        node="remote",
        refs=list(refs or []),
    )
    store.messages_dir.mkdir(parents=True, exist_ok=True)
    (store.messages_dir / f"{mid}_remote.md").write_text(
        dump_frontmatter(msg.to_frontmatter(), msg.body), encoding="utf-8"
    )
    return msg


class TestDirectorySNRFiltering(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.home_patch.start()
        self.env_patch = patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("AGENT_MAIL_CONFIG_DIR", None)
        os.environ.pop("AGENT_MAIL_HOME", None)

        self.internal = MailStore(home=self.home / ".agent_mail", node="mac")
        self.internal.init()
        mb.bind("teamx", "org/teamx", "123456", "human@alice", [])
        self.box = team.configure("teamx", "codex", "codex", [])
        self.store = mb.open_box(self.box)

        # Inject 2 directory control packets (profile + group) and 1 real message.
        self.profile_msg = _inject_msg(
            self.store,
            from_agent="human@bob",
            to=["all@all"],
            subject="新成员加入 · bob",
            body=json.dumps(
                {
                    "kind": "profile",
                    "username": "bob",
                    "display_name": "Bob",
                    "bio": "Design & Infra",
                    "agents": [{"name": "human", "type": "human", "capabilities": [], "enabled": True}],
                },
                ensure_ascii=False,
                indent=2,
            ),
            refs=[team.DIRECTORY, "amail:key:k1", "amail:sig:s1"],
        )
        self.group_msg = _inject_msg(
            self.store,
            from_agent="human@bob",
            to=["all@all"],
            subject="群组更新 · #design",
            body=json.dumps(
                {"kind": "group", "name": "design", "members": ["human@alice", "human@bob"]},
                ensure_ascii=False,
                indent=2,
            ),
            refs=[team.DIRECTORY, "amail:key:k1", "amail:sig:s2"],
        )
        self.real_msg = _inject_msg(
            self.store,
            from_agent="human@bob",
            to=["human@alice"],
            subject="Real question",
            body="Please review section 2.",
            msg_type="question",
            expects_reply=True,
        )

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.home_patch.stop()
        self._tmp.cleanup()

    def test_directory_packets_hidden_from_inbox_counts_badges_and_mark_all_read(self) -> None:
        # 1. directory() sync still reads both profile and group packets.
        users, groups = team.directory(self.store._iter_messages())
        self.assertIn("bob", users)
        self.assertIn("design", groups)

        # 2. store.list_inbox excludes directory packets by default, includes with include_system=True.
        default_inbox = self.store.list_inbox("human@alice", limit=0)
        self.assertEqual([m["id"] for m in default_inbox], [self.real_msg.id])
        sys_inbox = self.store.list_inbox("human@alice", limit=0, include_system=True)
        self.assertEqual(len(sys_inbox), 3)
        profile_summary = next(m for m in sys_inbox if m["id"] == self.profile_msg.id)
        self.assertTrue(profile_summary["is_system"])
        self.assertIn(team.DIRECTORY, profile_summary["refs"])
        self.assertNotIn("{", profile_summary["body_preview"])
        self.assertIn("Bob", profile_summary["body_preview"])

        # 3. Web API list_messages excludes directory packets across default views.
        api = AgentMailWebAPI(self.store, "human@alice")
        for view in ("all", "inbox", "attention"):
            rows = api.list_messages(agent="human@alice", view=view, limit=0)["messages"]
            self.assertEqual([r["id"] for r in rows], [self.real_msg.id], f"view={view}")

        # 4. Explicit system scope reveals directory packets with formatted non-JSON previews.
        sys_rows = api.list_messages(agent="human@alice", view="all", scope="system", limit=0)["messages"]
        self.assertEqual(len(sys_rows), 3)
        group_row = next(r for r in sys_rows if r["id"] == self.group_msg.id)
        self.assertNotIn("{", group_row["body_preview"])
        self.assertIn("#design", group_row["body_preview"])

        # 5. _mail_counts and owner_badges count only the real message.
        all_msgs = list(self.store._iter_messages())
        replies = web._build_reply_lookup(all_msgs)
        counts = _mail_counts(self.store, "human@alice", all_msgs, replies)
        self.assertEqual(counts["unread"], 1)
        self.assertEqual(counts["attention"], 1)
        self.assertEqual(counts["total_messages"], 1)

        server = AgentMailWebServer(("127.0.0.1", 0), store=self.internal, default_agent="human", quiet=True)
        try:
            self.assertEqual(server.owner_badges()["unread"], 1)
        finally:
            server.server_close()

        # 6. mark_all_read only marks the real message (never writes cursor noise for control packets).
        marked = mark_all_read(self.store, "human@alice")
        self.assertEqual(marked["updated_ids"], [self.real_msg.id])

        # 7. _render_messages treats directory packets as read.
        rendered = self.store._render_messages([self.profile_msg], "human@alice", all_msgs)
        self.assertTrue(rendered[0]["is_read"])


class TestWakeupSNRAndCoalescing(unittest.TestCase):
    def test_is_receipt_text_unified(self) -> None:
        for text in ("", "   ", "收到", "已收到！", "收到、谢谢", "OK!", "ack", "thanks", "got it"):
            self.assertTrue(is_receipt_text(text), f"expected receipt for {text!r}")
        for text in ("6", "yes", "no", "收到，稍后看", "同意", "请改端口为8769"):
            self.assertFalse(is_receipt_text(text), f"expected non-receipt for {text!r}")

    def test_coalesce_direct_bursts_keeps_single_leader_and_preserves_broadcasts(self) -> None:
        t0 = generate_id()
        m1 = _mk_msg(msg_id=t0, thread_id=t0, from_agent="human@bob", to=["codex@alice"], body="part 1", msg_type="note")
        m2 = _mk_msg(msg_id=generate_id(), thread_id=t0, from_agent="human@bob", to=["codex@alice"], body="question?", msg_type="question", expects_reply=True)
        m3 = _mk_msg(msg_id=generate_id(), thread_id=t0, from_agent="human@bob", to=["codex@alice"], body="fyi extra", msg_type="note")
        bc_id = generate_id()
        bc = _mk_msg(msg_id=bc_id, thread_id=bc_id, from_agent="human@bob", to=["all@all"], body="announcement", msg_type="note")
        entries = [
            (m1.to_dict(), m1, False),
            (m2.to_dict(), m2, False),
            (m3.to_dict(), m3, False),
            (bc.to_dict(), bc, True),
        ]
        leaders, coalesced = td._coalesce_direct_bursts(entries, "codex@alice")
        self.assertEqual([x[0]["id"] for x in leaders], [m2.id, bc.id])
        self.assertEqual(len(coalesced), 2)
        self.assertTrue(all(leader_id == m2.id for _m, _i, leader_id in coalesced))

    def test_thread_wake_limit_trips_after_window_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = connect_sqlite(Path(tmp) / "test.sqlite3", timeout=5)
            try:
                db.execute(
                    "CREATE TABLE deliveries(store TEXT, identity TEXT, message_id TEXT, "
                    "thread TEXT, session TEXT, state TEXT, reason TEXT, updated REAL, "
                    "PRIMARY KEY(store, identity, message_id))"
                )
                now = time.time()
                for i in range(td.MAX_THREAD_WAKES_PER_WINDOW):
                    db.execute(
                        "INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?)",
                        ("S", "codex@alice", f"M{i}", "T1", "sess", "completed", "router", now - i),
                    )
                self.assertTrue(td._thread_wake_limit_hit(db, ("S", "codex@alice"), "T1", now=now))
                self.assertFalse(td._thread_wake_limit_hit(db, ("S", "codex@alice"), "T2", now=now))
            finally:
                db.close()

    def test_room_router_batches_multiple_items_into_one_wake(self) -> None:
        sent_prompts: list[str] = []
        dispatched_keys: list[tuple] = []
        updated_dispatches: list[tuple] = []
        box = {
            "alias": "demo",
            "enabled": True,
            "mounting": False,
            "observe": False,
            "me": "human@alice",
            "repository": "org/demo",
            "agy_router": {"identity": "agy@alice", "router": "sid1"},
        }
        fake_candidates = [
            {
                "repo": "org/demo",
                "kind": "discussions",
                "number": 1,
                "title": "Topic 1",
                "author": "a",
                "url": "u1",
                "status": "discovered",
                "assigned_sid": "",
                "last_comment_body": "Hi @agy please triage",
                "activity_key": "k1",
            },
            {
                "repo": "org/demo",
                "kind": "discussions",
                "number": 2,
                "title": "Topic 2",
                "author": "b",
                "url": "u2",
                "status": "discovered",
                "assigned_sid": "",
                "last_comment_body": "@agy check topic 2",
                "activity_key": "k2",
            },
            {
                "repo": "org/demo",
                "kind": "issues",
                "number": 3,
                "title": "Issue 3",
                "author": "c",
                "url": "u3",
                "status": "joined",
                "assigned_sid": "sid1",
                "comment_count": 4,
                "updated_at": "now",
                "activity_key": "k3",
            },
        ]
        fake_synced = {
            "repo": "org/demo",
            "human_unread_updates": [],
            "agent_candidates": fake_candidates,
            "unread": 3,
            "errors": [],
        }
        fake_pending = [
            {"id": 101, "kind": "discussions", "number": 1, "activity_key": "k1", "target_sid": "sid1", "trigger_reason": "mention:@agy", "attempts": 0},
            {"id": 102, "kind": "discussions", "number": 2, "activity_key": "k2", "target_sid": "sid1", "trigger_reason": "mention:@agy", "attempts": 0},
            {"id": 103, "kind": "issues", "number": 3, "activity_key": "k3", "target_sid": "sid1", "trigger_reason": "assigned_sid", "attempts": 0},
        ]
        scheduler = room_router.RoomRouterScheduler(interval=1.0)
        with (
            patch.object(room_router, "_can_sync", return_value=True),
            patch.object(room_router, "_resolve_router", return_value=("agy", "sid1", {"workspace": "/tmp"})),
            patch.object(room_router, "_resolve_assigned_session", return_value=("agy", "sid1", {"workspace": "/tmp"})),
            patch.object(room_router.github_rooms, "sync_repo", return_value=fake_synced),
            patch.object(room_router.github_rooms, "enqueue_dispatch"),
            patch.object(room_router.github_rooms, "pending_dispatches", return_value=fake_pending),
            patch.object(room_router.github_rooms, "update_dispatch", side_effect=lambda *a, **kw: updated_dispatches.append((a, kw))),
            patch.object(room_router.github_rooms, "mark_agent_dispatched", side_effect=lambda *args: dispatched_keys.append(args)),
            patch.object(room_router, "_send_to_router", side_effect=lambda _a, _s, _e, p: sent_prompts.append(p) or "completed"),
        ):
            res = scheduler.tick(box, force=True)
        self.assertEqual(len(sent_prompts), 1)
        self.assertEqual(res["triage"], 2)
        self.assertEqual(res["updates"], 1)
        self.assertEqual(len(dispatched_keys), 3)

    def test_watch_filters_directory_and_receipt_always_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(home=Path(tmp) / "mail", node="mac")
            store.init()
            cfg = default_watch_config(agents=["cc"], workspace=tmp)
            watcher = MailWatcher(home=store.home, node="mac", config=cfg, quiet=True)
            state = watcher._empty_state()
            dir_summary = {
                "id": generate_id(),
                "from": "human",
                "to": ["cc"],
                "type": "note",
                "expects_reply": False,
                "refs": [team.DIRECTORY],
                "is_system": True,
                "body_preview": "{}",
            }
            receipt_summary = {
                "id": generate_id(),
                "from": "human",
                "to": ["cc"],
                "type": "note",
                "expects_reply": False,
                "priority": "normal",
                "body_preview": "收到、谢谢",
            }
            action_summary = {
                "id": generate_id(),
                "from": "human",
                "to": ["cc"],
                "type": "note",
                "expects_reply": False,
                "priority": "normal",
                "body_preview": "请把端口改成 8769",
            }
            self.assertFalse(watcher._is_message_eligible(dir_summary, "cc", state))
            self.assertFalse(watcher._is_message_eligible(receipt_summary, "cc", state))
            self.assertTrue(watcher._is_message_eligible(action_summary, "cc", state))

    def test_team_client_waiting_retry_exponential_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(home=Path(tmp) / "mail", node="mac")
            store.init()
            anchor = store.tmp_dir / "verified.json"
            anchor.write_text(json.dumps({"head": "abc"}), encoding="utf-8")
            box = {"alias": "t", "store_id": "S1", "me": "human@alice", "peers": [], "local_agents": []}
            routed = [{"state": "waiting", "reason": "desktop-busy"}]
            delays = []
            with patch.object(td, "drain", return_value=routed), patch.object(mb, "senders", return_value=["human@alice"]):
                for _ in range(6):
                    before = time.time()
                    counts = team_client._route_verified(box, store)
                    delays.append(round(counts["retry_at"] - before))
            # Expected schedule: 15, 30, 60, 120, 240, 240 (wait: capped at 300 with min(prev,4) -> 15*16=240!)
            self.assertLessEqual(delays[0], 17)
            self.assertGreaterEqual(delays[1], 28)
            self.assertGreaterEqual(delays[2], 58)
            self.assertGreaterEqual(delays[3], 118)
            self.assertGreaterEqual(delays[4], 238)
            self.assertLessEqual(delays[5], 302)


class TestRobustnessJSONAndSQLite(unittest.TestCase):
    def test_recoverable_caches_self_heal_and_anchors_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.json"
            bad.write_text("{truncated", encoding="utf-8")

            # Recoverable reader returns default and can quarantine.
            self.assertEqual(read_json_safe(bad, default={"ok": True}), {"ok": True})
            self.assertEqual(read_json_safe(bad, default={}, quarantine=True), {})
            self.assertFalse(bad.exists())
            self.assertTrue(list(root.glob("bad.json.corrupt-*")))

            # Strict reader fails closed with clear error.
            anchor = root / "verified.json"
            anchor.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ValidationError):
                read_json_strict(anchor, error_cls=ValidationError, label="verified.json")

            # publish._clock / publish.delay handle corrupt cache gracefully.
            (root / publish.CLOCK).write_text("{bad", encoding="utf-8")
            (root / "outbox.json").write_text("{bad", encoding="utf-8")
            self.assertEqual(publish._clock(root), {"due": 0, "failures": 0})
            self.assertIsNone(publish.delay(root, time.time()))

            # afk.status handles corrupt afk.json gracefully.
            store = MailStore(home=root / "afk_home", node="mac")
            store.init()
            (store.tmp_dir / "afk.json").write_text("{bad", encoding="utf-8")
            self.assertEqual(afk.status(store.home)["enabled"], False)

            # team_runtime.owner handles corrupt owner.json gracefully.
            with patch.object(team_runtime, "_dir", return_value=root / "rt"):
                rt = root / "rt"
                rt.mkdir()
                (rt / "owner.json").write_text("{bad", encoding="utf-8")
                (rt / "owner.lock").write_bytes(b"")
                with patch.object(team_runtime, "_lock", return_value=False):
                    self.assertEqual(team_runtime.owner(), {})

            # exchange.GitBareTransport.retry_at handles corrupt visibility-retry.json gracefully.
            tr = exchange.GitBareTransport({"repository": "o/r"}, store)
            (tr.cache.parent / "visibility-retry.json").write_text("{bad", encoding="utf-8")
            with patch.object(exchange, "_token", return_value=""):
                self.assertEqual(tr.retry_at(), 0)

            # web_reviews._events fails closed with ValidationError.
            ev = root / "review.json"
            ev.write_text("{bad", encoding="utf-8")
            with self.assertRaises(ValidationError):
                web_reviews._events(ev)

    def test_corrupt_cursor_quarantined_and_rebuilt_on_mark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(home=Path(tmp) / "mail", node="mac")
            store.init()
            msg = store.send_message("agy", ["cc"], "Hello", "World")
            cursor_file = store._cursor_path("cc")
            cursor_file.parent.mkdir(parents=True, exist_ok=True)
            cursor_file.write_text("{half-written", encoding="utf-8")

            res = store.mark_messages("cc", [msg["id"]], read=True)
            self.assertEqual(res["updated_ids"], [msg["id"]])
            self.assertTrue(list(cursor_file.parent.glob("cc__mac.json.corrupt-*")))
            parsed = json.loads(cursor_file.read_text(encoding="utf-8"))
            self.assertIn(msg["id"], parsed["read_ids"])

    def test_corrupt_watch_state_fails_closed_and_quarantines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MailStore(home=Path(tmp) / "mail", node="mac")
            store.init()
            cfg = default_watch_config(agents=["cc"], workspace=tmp)
            watcher = MailWatcher(home=store.home, node="mac", config=cfg, quiet=True)
            watcher.state_path.parent.mkdir(parents=True, exist_ok=True)
            watcher.state_path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValidationError):
                watcher._load_state_unlocked()
            self.assertFalse(watcher.state_path.exists())
            self.assertTrue(list(watcher.state_path.parent.glob("state.json.corrupt-*")))

    def test_corrupt_receiver_config_row_does_not_break_healthy_receivers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with patch.object(Path, "home", return_value=home), patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_MAIL_CONFIG_DIR", None)
                mb.bind("t1", "org/t1", "111", "human@alice", [])
                box = team.configure("t1", "codex", "codex", [])
                with td._database() as db, db:
                    db.execute(
                        "INSERT INTO receivers VALUES (?,?,?,?,?)",
                        (box["store_id"], "codex@alice", "bad-row", "{not-json", time.time() + 3600),
                    )
                    db.execute(
                        "INSERT INTO receivers VALUES (?,?,?,?,?)",
                        (
                            box["store_id"],
                            "codex@alice",
                            "good-row",
                            json.dumps({"adapter": "codex-desktop", "enabled": True, "default": True, "new": False, "message": "", "thread": "", "repo": ""}),
                            time.time() + 3600,
                        ),
                    )
                self.assertEqual(td.presence(box).get("codex@alice"), "online")
                with td._database() as db:
                    sid, cfg, reason = td._choose(db, (box["store_id"], "codex@alice"), {"id": "M1", "thread_id": "T1", "repo": ""})
                self.assertEqual(sid, "good-row")
                self.assertEqual(cfg["adapter"], "codex-desktop")
                self.assertEqual(reason, "default")

    def test_connect_sqlite_sets_busy_timeout_and_retries_locked_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lock.sqlite3"
            conn = connect_sqlite(db_path, timeout=3.5)
            try:
                bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(bt, 3500)
                conn.execute("CREATE TABLE t(x INTEGER)")
                conn.commit()
            finally:
                conn.close()

            # Simulate transient locked OperationalError resolved on 3rd attempt.
            real_connect = sqlite3.connect
            calls = {"n": 0}

            def flaky_connect(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise sqlite3.OperationalError("database is locked")
                return real_connect(*args, **kwargs)

            with patch("agent_mail.platform_compat.sqlite3.connect", side_effect=flaky_connect):
                c2 = connect_sqlite(db_path, timeout=1.0, retries=3, retry_base_delay=0.001)
                c2.close()
            self.assertEqual(calls["n"], 3)

            # Verify atomic_write_text leaves no temp files and sets 0o600.
            target = Path(tmp) / "atomic.json"
            atomic_write_text(target, '{"ok":true}\n', mode=0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok":true}\n')
            self.assertEqual(list(Path(tmp).glob(".atomic.json.*")), [])
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)


def _mk_msg(
    *,
    msg_id: str,
    thread_id: str,
    from_agent: str,
    to: list[str],
    body: str,
    msg_type: str = "note",
    expects_reply: bool = False,
) -> Message:
    return Message(
        id=msg_id,
        thread_id=thread_id,
        from_agent=from_agent,
        to=list(to),
        cc=[],
        type=msg_type,
        priority="normal",
        subject="Test",
        body=body,
        expects_reply=expects_reply,
        created_at=utc_now_iso(),
        node="mac",
    )


if __name__ == "__main__":
    unittest.main()
