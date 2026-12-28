"""Reserve Codex notifications for a single desktop heartbeat. Never send or ACK mail."""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

# The installed skill can be a symlink into the Agent Mail checkout.
ROOT = Path(__file__).resolve().parents[3]
if (ROOT / "agent_mail" / "router.py").is_file():
    sys.path.insert(0, str(ROOT))

from agent_mail.desktop import Desktop
from agent_mail.router import MailRouter
from agent_mail.store import MailStore, resolve_home
from agent_mail.watch import load_watch_config

ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
LEASE = 900


class Inbox:
    def __init__(self, home, db, config, workspace):
        self.config = config
        self.hub = config["router"]
        self.sessions = config["sessions"]
        self.workspace = workspace
        if self.hub not in self.sessions:
            raise ValueError("Router must be in the allowlist")
        for sid, entry in self.sessions.items():
            if str(uuid.UUID(sid)) != sid:
                raise ValueError("Expected canonical Codex thread UUID")
            if not isinstance(entry["project"], str) or not entry["project"].strip():
                raise ValueError("Expected a non-empty project name")
            words = entry["keywords"]
            if not isinstance(words, list) or any(not isinstance(w, str) or not w.strip() for w in words):
                raise ValueError("Expected a list of non-empty keywords")
        self.store = MailStore(home=home)
        self.router = MailRouter(self.store)
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries(
            id TEXT PRIMARY KEY, tid TEXT, session TEXT, reason TEXT,
            state TEXT, updated INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS by_thread ON deliveries(tid, state)")
        db.execute("CREATE TABLE IF NOT EXISTS health(key TEXT PRIMARY KEY, value INTEGER)")

        db.execute("CREATE TABLE IF NOT EXISTS busy(id TEXT PRIMARY KEY, since INTEGER)")
        self._core = None

    @property
    def core(self):
        if self._core is None:
            core = Desktop(self.store, "codex")
            # Import the old local ledger once. Pending sends remain uncertain.
            key = "desktop:" + core.scope[0]
            migrated = self.db.execute("SELECT 1 FROM health WHERE key=?", (key,)).fetchone()
            bindings, history = {}, {}
            if not migrated:
                for mid, tid, sid, state in self.db.execute(
                        "SELECT id,tid,session,state FROM deliveries ORDER BY rowid"):
                    history[mid] = dict(delivered_to_session=sid, thread_id=tid,
                                        role="router" if sid == self.hub else "worker",
                                        uncertain=state != "queued")
                    if state == "queued" and sid != self.hub:
                        bindings[tid] = dict(session_id=sid)
            core.seed(self.config, bindings, history)
            if not migrated:
                with self.db:
                    self.db.execute("INSERT OR IGNORE INTO health VALUES(?,1)", (key,))
            self._core = core
        return self._core

    def heartbeat(self):
        if self.core.hub() != self.hub:
            raise RuntimeError("Desktop router unavailable or changed")
        self.sessions = self.core.sessions()
        agents = load_watch_config(home=self.store.home)["agents"]
        if agents.get("codex", {"enabled": False}).get("enabled", True):
            raise RuntimeError("Check codex watch ownership before polling")
        sessions = self.router.list_sessions(include_stale=True)
        if any(s["session_id"] == self.hub and s["agent"] != "codex" for s in sessions):
            raise RuntimeError("Session ID already taken")
        sessions = [s for s in sessions if s["is_live"]]
        if any(s["agent"] == "codex" and s["role"] == "router" and
               s["session_id"] != self.hub for s in sessions):
            raise RuntimeError("Second live codex router")
        self.router.register_session(agent="codex", session_id=self.hub, role="router",
                                     label="Codex · Agent Mail", workspace=str(self.workspace),
                                     ttl_seconds=LEASE, wake_mode="wait")
        return [s for s in sessions if s["agent"] == "codex"]

    def scan(self, now=None, *, defer=None):
        """Reserve a batch. An optional defer(mid, sid) runs inside the transaction."""
        now = int(time.time()) if now is None else now
        out = []
        deferred_threads = set()
        core = self.core
        core.reconcile()
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            live = self.heartbeat()
            messages = self.store.list_inbox(agent_id="codex", unread_only=False, limit=0)
            from agent_mail import quiet
            quiet.stage(self.store, "codex", messages)
            # An ACK or archive can remove a reservation from the inbox before
            # finish runs. Such rows must not block later replies indefinitely.
            outstanding = {m["id"] for m in messages if not m.get("is_acked") and not m.get("is_replied")}
            for mid, in db.execute("SELECT id FROM busy").fetchall():
                if mid not in outstanding or (core.delivery(mid) or {}).get("state") in {"handled", "review", "delivered"}:
                    db.execute("DELETE FROM busy WHERE id=?", (mid,))
            for mid, in db.execute("SELECT id FROM deliveries WHERE state IN ('pending','checking')").fetchall():
                if mid not in outstanding:
                    core.finish(mid, "handled")
                    db.execute("UPDATE deliveries SET state='review', updated=? WHERE id=?", (now, mid))
            for m in reversed(messages):
                if m["id"] not in outstanding or m["from"] in {"codex", "agent-mail-watch"}:
                    continue
                mid = m["id"]
                if not ID.fullmatch(mid):
                    raise ValueError("Invalid Agent Mail message ID")
                prev = db.execute("SELECT state, updated FROM deliveries WHERE id=?", (mid,)).fetchone()
                if prev and prev[0] == "review" and (core.delivery(mid) or {}).get("state") == "delegated":
                    db.execute("DELETE FROM deliveries WHERE id=?", (mid,))
                    prev = None
                if prev:
                    if prev[0] in {"queued", "review"} or now - prev[1] < LEASE:
                        continue
                    # A crash after sending is indistinguishable from a failed send.
                    sid, why, action = self.hub, "delivery-uncertain", "review"
                    db.execute("UPDATE deliveries SET state='checking',updated=? WHERE id=?", (now, mid))
                else:
                    # A deferred head has no reservation. Keep later replies
                    # behind it even if they explicitly switch sessions.
                    if m["thread_id"] in deferred_threads:
                        continue
                    # Do not inherit a new owner until the previous send is confirmed.
                    if db.execute("SELECT 1 FROM deliveries WHERE tid=? AND state IN ('pending','checking')",
                                  (m["thread_id"],)).fetchone():
                        continue
                    route = self.router.route_message(m, "codex", dry_run=True, unmatched_policy="wait")
                    if route["action"] not in {"offered", "wait"}:
                        continue  # An existing offer, acceptance, or monitor already owns this.
                    choice = core.route(m, live)
                    if not choice:
                        continue
                    sid, why = choice["session_id"], choice["reason"]
                    if defer and defer(mid, sid):
                        deferred_threads.add(m["thread_id"])
                        continue
                    if not core.reserve(m, choice):
                        continue
                    action = "triage" if sid == self.hub else "dispatch"
                    db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,?)",
                               (mid, m["thread_id"], sid, why, "pending", now))
                out.append(dict(id=mid, session=sid, reason=why, action=action))
                if len(out) >= 8:
                    break
            db.execute("INSERT OR REPLACE INTO health VALUES ('last_scan', ?)", (now,))
        return out

    def status(self):
        stamp = self.db.execute("SELECT value FROM health WHERE key='last_scan'").fetchone()
        rows = self.db.execute("SELECT id, session, reason, state, updated FROM deliveries "
                               "ORDER BY updated DESC LIMIT 20").fetchall()
        return dict(last_scan=datetime.fromtimestamp(stamp[0]).astimezone().isoformat() if stamp else None,
                    router=self.hub, projects=len(self.sessions) - 1, deliveries=rows)

    def finish(self, mid, outcome):
        if outcome not in {"queued", "review", "triaged", "handled"}:
            raise ValueError("Unknown delivery result")
        core = self.core
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            rec = db.execute("SELECT session, state FROM deliveries WHERE id=?", (mid,)).fetchone()
            if not rec or rec[1] not in {"pending", "checking"}:
                raise ValueError("No pending delivery")
            if outcome == "queued" and (rec[0] == self.hub or rec[1] == "checking"):
                raise ValueError("Requires local review")
            if outcome == "triaged" and (rec[0] != self.hub or rec[1] == "checking"):
                raise ValueError("Expected active triage")
            core.finish(mid, "delivered" if outcome in {"queued", "triaged"} else outcome)
            outcome = "queued" if outcome == "queued" else "review"
            db.execute("UPDATE deliveries SET state=?,updated=? WHERE id=?",
                       (outcome, int(time.time()), mid))


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, help="Private directory with sessions.json")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("scan", help="Refresh presence and reserve up to eight notifications")
    commands.add_parser("heartbeat", help="Refresh only the router registration")
    commands.add_parser("status", help="Show last scan and delivery metadata")
    finish = commands.add_parser("finish", help="Record a notification outcome without ACK")
    finish.add_argument("id")
    finish.add_argument("outcome", choices=["queued", "review", "triaged"])
    args = parser.parse_args(argv)
    home = resolve_home()
    state = (args.state_dir or home / "tmp" / "codex-router").expanduser().resolve()
    config = json.loads((state / "sessions.json").read_text(encoding="utf-8"))
    if args.cmd != "status" and os.getenv("CODEX_THREAD_ID") != config["router"]:
        parser.error("Only the bound Codex thread can consume this inbox")
    with closing(sqlite3.connect(state / "delivery.sqlite3", timeout=10)) as db:
        inbox = Inbox(home, db, config, state)
        if args.cmd == "scan":
            print(json.dumps(inbox.scan()))
        elif args.cmd == "heartbeat":
            inbox.heartbeat()
            print(inbox.hub)
        elif args.cmd == "status":
            print(json.dumps(inbox.status()))
        else:
            inbox.finish(args.id, args.outcome)


if __name__ == "__main__":
    main()
