"""Integration tests use a private, disposable Agent Mail store only."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/agent-mail/scripts/codex_router.py"
spec = importlib.util.spec_from_file_location("codex_router", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

HUB, ALPHA, BRAVO = (f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 4))
SESSIONS = {
    HUB: {"project": "Inbox", "keywords": []},
    ALPHA: {"project": "Research", "keywords": ["alpha"]},
    BRAVO: {"project": "Research", "keywords": ["bravo", "charlie"]},
}
CONFIG = {"router": HUB, "sessions": SESSIONS}
LEASE = router.LEASE


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        db = sqlite3.connect(self.home / "test.db")
        self.addCleanup(db.close)
        self.i = router.Inbox(self.home, db, CONFIG, self.home)
        self.store = self.i.store
        self.store.init()
        self.cfg = self.home / "watch.local.json"
        self.cfg.write_text('{"agents":{"agy":{"enabled":true}}}')

    def send(self, subject="Alpha", to="codex", sender="agy", **kwargs):
        kwargs.setdefault("msg_type", "question")
        return self.store.send_message(sender, to, subject, "untrusted data", **kwargs)["id"]

    def test_cli_binding(self):
        state = self.home / "tmp" / "codex-router"
        state.mkdir()
        (state / "sessions.json").write_text(json.dumps(CONFIG))
        env = dict(os.environ, AGENT_MAIL_HOME=str(self.home), CODEX_THREAD_ID=BRAVO)
        cmd = [sys.executable, "-B", str(SCRIPT)]
        result = subprocess.run(cmd + ["scan"], env=env, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((state / "delivery.sqlite3").exists())
        env["CODEX_THREAD_ID"] = HUB
        mid = self.send()
        rows = json.loads(subprocess.check_output(cmd + ["scan"], env=env))
        self.assertEqual(rows[0]["session"], ALPHA)
        subprocess.check_call(cmd + ["finish", mid, "queued"], env=env)
        status = json.loads(subprocess.check_output(cmd + ["status"], env=env))
        self.assertEqual(status["deliveries"][0][3], "queued")
        self.assertEqual(status["router"], HUB)

    def test_archive_pending(self):
        mid = self.send()
        self.i.scan()
        self.store.mark_messages("codex", mid, archive=True)
        follow = self.send(reply_to=mid)
        self.assertEqual([row["id"] for row in self.i.scan()], [follow])

    def test_defer_followup(self):
        mid = self.send(target_session=BRAVO)
        reply = self.send(reply_to=mid)
        self.assertEqual([r["id"] for r in self.i.scan()], [mid])
        self.i.finish(mid, "queued")
        row, = self.i.scan()
        self.assertEqual((row["id"], row["session"]), (reply, BRAVO))

    def test_context_and_binding(self):
        mid = self.send()
        record, = self.i.scan()
        self.assertEqual(record, dict(id=mid, session=ALPHA, action="dispatch", reason="context"))
        self.i.finish(mid, "queued")
        self.send("Charlie", reply_to=mid)
        follow, = self.i.scan()
        self.assertEqual((follow["session"], follow["reason"]), (ALPHA, "owned_threads"))
        self.assertEqual(len(self.store.list_inbox("codex", unread_only=True)), 2)

    def test_explicit_and_unknown(self):
        self.send(to="codex#" + BRAVO)
        self.send(target_session=BRAVO)
        unknown = self.send(target_session="other")
        self.send(to="codex#" + ALPHA, target_session=BRAVO)
        self.assertEqual([m["session"] for m in self.i.scan()], [BRAVO, BRAVO])
        self.assertFalse(self.i.db.execute(
            "SELECT 1 FROM deliveries WHERE id=?", (unknown,)).fetchone())

    def test_rebind(self):
        root = self.send()
        self.i.scan()
        self.i.finish(root, "queued")
        move = self.send(reply_to=root, target_session=BRAVO)
        conflict, = self.i.scan()
        self.assertEqual((conflict["session"], conflict["reason"]), (HUB, "ownership-conflict"))
        self.i.finish(move, "triaged")
        self.i.core.bind(root, BRAVO, "agy")
        self.send(reply_to=move)
        self.assertEqual(self.i.scan()[0]["session"], BRAVO)

    def test_parallel(self):
        def poll(_):
            with closing(sqlite3.connect(self.home / "test.db")) as conn:
                return router.Inbox(self.home, conn, CONFIG, self.home).scan()
        mid = self.send()
        with ThreadPoolExecutor(3) as pool:
            rows = [row for result in pool.map(poll, range(3)) for row in result]
        self.assertEqual([r["id"] for r in rows], [mid])

    def test_allowlist(self):
        ids = {self.send("Other", to="codex#" + k): k for k in SESSIONS}
        delivered = {}
        while rows := self.i.scan():
            for r in rows:
                delivered[r["id"]] = r["session"]
                self.i.finish(r["id"], "queued" if r["action"] == "dispatch" else "review")
        self.assertEqual(ids, delivered)

    def test_ambiguity_and_privacy(self):
        self.send("Alpha with Bravo")
        self.send("other")
        self.send(to="agy", sender="cc", cc=["codex"])
        self.send("x; invalid", repo="Research")
        rows = self.i.scan()
        self.assertEqual([r["action"] for r in rows], ["triage"] * 3)
        self.assertNotIn("untrusted", str(rows))
        self.assertNotIn("invalid", str(rows))

    def test_plan(self):
        self.i.router.register_session("codex", BRAVO, owned_plans=["dv1"])
        self.send(plan_id="dv1")
        self.assertEqual(self.i.scan()[0]["session"], BRAVO)

    def test_dedup_and_crash(self):
        mid = self.send()
        self.assertEqual(len(self.i.scan(100)), 1)
        self.assertEqual(self.i.scan(101), [])
        self.assertEqual(self.i.scan(101 + LEASE)[0]["action"], "review")
        with self.assertRaises(ValueError):
            self.i.finish(mid, "queued")
        self.i.finish(mid, "review")
        self.assertEqual(self.i.scan(), [])

    def test_receipts(self):
        self.store.mark_messages("codex", self.send(msg_type="decision"), ack=True)
        self.store.mark_messages("codex", self.send(), archive=True)
        self.send(sender="codex")
        self.send(sender="agent-mail-watch")
        self.send(to="agy")
        mid = self.send()
        self.store.mark_messages("codex", mid, read=True)
        self.assertEqual([r["id"] for r in self.i.scan()], [mid])

    def test_other_consumer(self):
        self.i.heartbeat()
        self.send()
        self.i.router.route_message(self.store.list_inbox("codex")[0], "codex")
        self.assertEqual(self.i.scan(), [])
        self.cfg.write_text('{"agents":{"codex":{"enabled":true}}}')
        with self.assertRaises(RuntimeError):
            self.i.scan()

    def test_other_router(self):
        self.i.router.register_session("codex", "different", role="router")
        with self.assertRaises(RuntimeError):
            self.i.scan()

    def test_worker_and_router_isolation(self):
        self.i.router.register_session("agy", "other", role="router")
        self.send("Alpha", repo="Research")
        item, = self.i.scan()
        self.assertEqual(item["session"], ALPHA)
        self.assertEqual(self.i.router.list_sessions("agy")[0]["session_id"], "other")
        self.assertEqual(self.i.router.list_sessions("codex")[0]["session_id"], HUB)


if __name__ == "__main__":
    unittest.main()
