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

from agent_mail.models import parse_recipient_address
from agent_mail.router import MailRouter
from agent_mail.store import MailStore, resolve_home
from agent_mail.watch import load_watch_config

ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
LEASE = 900


def match(text, word):
    return re.search(r"(?<![a-z0-9])" + re.escape(word.casefold()) +
                     r"(?![a-z0-9])", text.casefold()) is not None


def choose(m, db, live, hub, sessions):
    addresses = [parse_recipient_address(a) for a in m["to"] + m.get("cc", [])]
    explicit = {s for a, s in addresses if a == "codex" and s}
    if m.get("target_session"):
        explicit.add(m["target_session"])
    if explicit:
        if len(explicit) == 1 and next(iter(explicit)) in sessions:
            return next(iter(explicit)), "explicit"
        return hub, "unknown-or-multiple-targets"
    tid, plan = m["thread_id"], m.get("plan_id")
    for field, value in (("owned_threads", tid), ("owned_plans", plan)):
        if not value:
            continue
        owners = {s["session_id"] for s in live if value in s.get(field, [])}
        if field == "owned_threads":
            owners.update(r[0] for r in db.execute(
                "SELECT session FROM deliveries WHERE tid=? AND state='queued' "
                "ORDER BY rowid DESC LIMIT 1",
                (tid,)))
        if owners:
            if len(owners) == 1 and next(iter(owners)) in sessions:
                return next(iter(owners)), field
            return hub, "ownership-conflict"
    repo = Path(m.get("repo", "").rstrip("/")).name.removesuffix(".git")
    text = " ".join([repo, m["subject"], plan or "", *m.get("touched_files", [])])
    hits = {sid for sid, s in sessions.items() if any(match(text, w) for w in s["keywords"])}
    projects = {sid for sid, s in sessions.items() if repo.casefold() == s["project"].casefold()}
    if hits and projects:
        hits &= projects
    elif not hits:
        hits = projects
    if len(hits) == 1:
        return next(iter(hits)), "context"
    return hub, "ambiguous-or-unmatched"


class Inbox:
    def __init__(self, home, db, config, workspace):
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

    def heartbeat(self):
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
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            live = self.heartbeat()
            messages = self.store.list_inbox(agent_id="codex", unread_only=False, limit=0)
            # An ACK or archive can remove a reservation from the inbox before
            # finish runs. Such rows must not block later replies indefinitely.
            outstanding = {m["id"] for m in messages if not m.get("is_acked")}
            for mid, in db.execute("SELECT id FROM deliveries WHERE state IN ('pending','checking')").fetchall():
                if mid not in outstanding:
                    db.execute("UPDATE deliveries SET state='review', updated=? WHERE id=?", (now, mid))
            for m in reversed(messages):
                if m.get("is_acked") or m["from"] in {"codex", "agent-mail-watch"}:
                    continue
                mid = m["id"]
                if not ID.fullmatch(mid):
                    raise ValueError("Invalid Agent Mail message ID")
                prev = db.execute("SELECT state, updated FROM deliveries WHERE id=?", (mid,)).fetchone()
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
                    sid, why = choose(m, db, live, self.hub, self.sessions)
                    if why == "unknown-or-multiple-targets":
                        # This session may be registered on another device.
                        # No local reservation, so binding it later still works.
                        continue
                    if not any(parse_recipient_address(a)[0] == "codex" for a in m["to"]):
                        sid, why = self.hub, "indirect"
                    if defer and defer(mid, sid):
                        deferred_threads.add(m["thread_id"])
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
        if outcome not in {"queued", "review"}:
            raise ValueError("Unknown delivery result")
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            rec = db.execute("SELECT session, state FROM deliveries WHERE id=?", (mid,)).fetchone()
            if not rec or rec[1] not in {"pending", "checking"}:
                raise ValueError("No pending delivery")
            if outcome == "queued" and (rec[0] == self.hub or rec[1] == "checking"):
                raise ValueError("Requires local review")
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
    finish.add_argument("outcome", choices=["queued", "review"])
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
