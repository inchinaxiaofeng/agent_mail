"""Receiver-owned desktop registry and delivery state. Only local, internal mail."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .live_platform import ensure_private_file
from .models import REPLY_REQUIRED_TYPES, parse_recipient_address
from .store import AgentMailError, ValidationError

ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ENV = {"codex": "CODEX_THREAD_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}
QUESTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS questions(
 store TEXT, agent TEXT, mid TEXT, tid TEXT, sid TEXT, peer TEXT, answer TEXT,
 PRIMARY KEY(store,agent,mid));
"""
SCHEMA = QUESTION_SCHEMA + """
CREATE TABLE IF NOT EXISTS sessions(
 store TEXT, agent TEXT, sid TEXT, role TEXT, meta TEXT, origin TEXT, enabled INTEGER,
 PRIMARY KEY(store,agent,sid));
CREATE UNIQUE INDEX IF NOT EXISTS single_hub ON sessions(store,agent) WHERE role='router' AND enabled=1;
CREATE TABLE IF NOT EXISTS bindings(
 store TEXT, agent TEXT, tid TEXT, sid TEXT, peer TEXT, source TEXT, updated REAL,
 PRIMARY KEY(store,agent,tid));
CREATE TABLE IF NOT EXISTS deliveries(
 store TEXT, agent TEXT, mid TEXT, tid TEXT, sid TEXT, peer TEXT, role TEXT,
 state TEXT, reason TEXT, updated REAL, PRIMARY KEY(store,agent,mid));
CREATE INDEX IF NOT EXISTS thread_jobs ON deliveries(store,agent,tid,state);
CREATE TABLE IF NOT EXISTS delegations(
 store TEXT, agent TEXT, mid TEXT, router TEXT, worker TEXT, updated REAL,
 PRIMARY KEY(store,agent,mid));
"""


def require(ok, reason):
    if not ok:
        raise ValidationError(reason)


def record_question(db, scope, mid, tid, sid, peer):
    db.execute(
        "INSERT OR IGNORE INTO questions VALUES(?,?,?,?,?,?,NULL)",
        (*scope, mid, tid, sid, peer),
    )


def wait_limit(db, scope, parent):
    # Old registries remain readable without a migration or write on inspection.
    if not parent or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wait_limits'"
    ).fetchone():
        return None
    return db.execute(
        "SELECT cancelled,deadline FROM wait_limits WHERE store=? AND agent=? AND mid=?",
        (*scope, parent),
    ).fetchone()


def stopped(db, scope, parent):
    row = wait_limit(db, scope, parent)
    if not row:
        return ""
    if row["cancelled"]:
        return "cancelled"
    return "expired" if row["deadline"] and row["deadline"] <= time.time() else ""


def question_for(db, scope, msg, peer):
    return db.execute(
        "SELECT sid,answer FROM questions WHERE store=? AND agent=? AND mid=? "
        "AND tid=? AND peer=?",
        (*scope, msg["reply_to"], msg["thread_id"], peer),
    ).fetchone()


def reserve_answer(db, scope, mid, parent):
    db.execute(
        "UPDATE questions SET answer=? WHERE store=? AND agent=? AND mid=?",
        (mid, *scope, parent),
    )


def current_session(agent):
    return os.environ.get(ENV[agent], "").strip()


def one_peer(msg, agent):
    """No implicit trust for CC, group or external addresses."""
    if msg.get("cc") or len(msg["to"]) != 1:
        return ""
    target = parse_recipient_address(msg["to"][0])[0]
    sender = msg["from"]
    peer = target if sender == agent else sender if target == agent else ""
    return peer if peer not in (agent, "all", "agent-mail-watch") and SESSION.fullmatch(peer) else ""


def explicit(msg, agent):
    targets = {
        s for a, s in map(parse_recipient_address, msg["to"] + msg.get("cc", [])) if a == agent and s
    }
    if msg.get("target_session"):
        targets.add(msg["target_session"])
    return targets


def receipt(msg):
    # Only suppress whole receipts, never short answers such as "6", "yes" or "no".
    text = msg.get("body", msg.get("body_preview", ""))
    compact = re.sub(r"[\s,，.。！!、]+", "", text).casefold()
    return not compact or bool(re.fullmatch(
        r"(?:已?收到|收悉|好的?|明白|了解|谢谢|多谢|ack|ok|thanks?|thankyou|gotit)+", compact
    ))


def invitation(msg):
    from .invitations import PREFIX
    return (msg.get("subject") or "").startswith(PREFIX)


def context(msg, sessions):
    repo = Path((msg.get("repo") or "").rstrip("/")).name.removesuffix(".git").casefold()
    text = " ".join(
        [repo, msg["subject"], msg.get("plan_id") or "", *msg.get("touched_files", [])]
    ).casefold()
    hits, projects = set(), set()
    for sid, meta in sessions.items():
        if meta["role"] != "worker":
            continue
        names = [meta.get("project", ""), meta.get("repo", "")]
        if repo and any(Path(n).name.removesuffix(".git").casefold() == repo for n in names if n):
            projects.add(sid)
        if any(
            re.search(r"(?<![a-z0-9])" + re.escape(k.casefold()) + r"(?![a-z0-9])", text)
            for k in meta.get("keywords", [])
            if k
        ):
            hits.add(sid)
    candidates = hits & projects if hits and projects else hits or projects
    return next(iter(candidates)) if len(candidates) == 1 else ""


class Desktop:
    def __init__(self, store, agent, *, readonly=False):
        require(agent in ENV and not store.mailbox, "Internal Desktop identity required")
        meta = json.loads(store.meta_path.read_text(encoding="utf-8"))
        require(
            not meta.get("external") and ID.fullmatch(meta.get("store_id", "")),
            "Invalid internal store",
        )
        self.store, self.agent = store, agent
        self.scope = (meta["store_id"], agent)
        root = store.tmp_dir / "desktop"
        require(not root.is_symlink() and not store.tmp_dir.is_symlink(), "Unsafe desktop state")
        self.readonly = readonly
        self.path = root / "desktop.sqlite3"
        self.signal = root / (agent + ".wake")
        if readonly:
            require(self.path.is_file() and not self.path.is_symlink(), "No local Desktop registry")
            return
        ensure_private_file(self.path)
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)

    def connect(self):
        if self.readonly:
            db = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=10)
        else:
            db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def tx(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def notify(self):
        ensure_private_file(self.signal, touch=True)

    def _sessions(self, db):
        return {
            r["sid"]: dict(json.loads(r["meta"]), role=r["role"], origin=r["origin"])
            for r in db.execute(
                "SELECT * FROM sessions WHERE store=? AND agent=? AND enabled=1", self.scope
            )
        }

    def configured(self):
        """Revoked sessions still count. Another agent sharing the DB does not."""
        with closing(self.connect()) as db:
            return (
                db.execute(
                    "SELECT 1 FROM sessions WHERE store=? AND agent=? LIMIT 1", self.scope
                ).fetchone()
                is not None
            )

    def sessions(self):
        with closing(self.connect()) as db:
            return self._sessions(db)

    def hub(self):
        return next((k for k, v in self.sessions().items() if v["role"] == "router"), "")

    def register(self, sid, workspace, repo="", keywords=(), role="worker", *, replies_only=False):
        require(SESSION.fullmatch(sid) and role in ("router", "worker"), "Invalid Desktop role or ID")
        workspace = Path(workspace).resolve(strict=True)
        require(workspace.is_dir(), "Expected a directory")
        info = dict(
            workspace=str(workspace), project=workspace.name, repo=repo, keywords=list(keywords)
        )
        if replies_only:
            require(role == "worker" and not repo and not keywords, "Reply-only sessions cannot claim projects")
            info["replies_only"] = True
        with self.tx() as db:
            old = self._sessions(db)
            if sid in old:
                require(old[sid]["role"] == role, "Cannot silently change session role")
                if not keywords:
                    info["keywords"] = old[sid]["keywords"]
                if not repo:
                    info["repo"] = old[sid].get("repo", "")
            if role == "router":
                require(
                    not any(k != sid and v["role"] == "router" for k, v in old.items()), "Router exists"
                )
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?,'desktop',1)",
                (*self.scope, sid, role, json.dumps(info)),
            )
        self.notify()
        return dict(session_id=sid, role=role, **info)

    def unregister(self, sid):
        with self.tx() as db:
            require(
                db.execute(
                    "UPDATE sessions SET enabled=0,origin='revoked' WHERE store=? AND agent=? AND sid=? AND enabled=1",
                    (*self.scope, sid),
                ).rowcount,
                "Unknown active Desktop session",
            )
            db.execute(
                "UPDATE bindings SET sid='',source='revoked',updated=? WHERE store=? AND agent=? AND sid=?",
                (time.time(), *self.scope, sid),
            )
            db.execute(
                "UPDATE deliveries SET state='review',reason='revoked' WHERE store=? AND agent=? AND sid=? AND state IN ('busy','delegated','reserved')",
                (*self.scope, sid),
            )
        self.notify()

    def seed(self, config, bindings=None, dispatched=None):
        """Existing local maps are bootstrap input, never able to undo a tombstone."""
        router = config.get("router", "")
        with self.tx() as db:
            for sid, entry in config.get("sessions", {}).items():
                if SESSION.fullmatch(sid):
                    info = dict(
                        project=entry.get("project", ""),
                        keywords=entry.get("keywords", []),
                        workspace=entry.get("workspace", ""),
                        repo=entry.get("repo", ""),
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO sessions VALUES(?,?,?,?,?,'legacy',1)",
                        (*self.scope, sid, "router" if sid == router else "worker", json.dumps(info)),
                    )
            sessions = self._sessions(db)
            for tid, entry in (bindings or {}).items():
                sid = entry.get("session_id", "")
                if not ID.fullmatch(tid) or sid not in sessions or sid == router:
                    continue
                if self._binding(db, tid):
                    continue
                peer = entry.get("peer", "")
                if not peer:
                    try:
                        root, _ = self.store._resolve_message(tid)
                        peer = one_peer(root.to_dict(), self.agent)
                    except (LookupError, OSError, ValueError, AgentMailError):
                        continue
                if peer:
                    db.execute(
                        "INSERT OR IGNORE INTO bindings VALUES(?,?,?,?,?,'legacy',?)",
                        (*self.scope, tid, sid, peer, time.time()),
                    )
            for mid, r in (dispatched or {}).items():
                if not ID.fullmatch(mid):
                    continue
                sid = r.get("delivered_to_session", "")
                if not sid:
                    continue
                role = r.get("role", "worker")
                state = (
                    "review" if r.get("uncertain") else "triaged" if role == "router" else "delivered"
                )
                db.execute(
                    "INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        *self.scope,
                        mid,
                        r.get("thread_id", ""),
                        sid,
                        "",
                        role,
                        state,
                        "legacy",
                        time.time(),
                    ),
                )

    def _binding(self, db, tid):
        return db.execute(
            "SELECT * FROM bindings WHERE store=? AND agent=? AND tid=?", (*self.scope, tid)
        ).fetchone()

    def _delivery(self, db, mid):
        return db.execute(
            "SELECT * FROM deliveries WHERE store=? AND agent=? AND mid=?", (*self.scope, mid)
        ).fetchone()

    def delivery(self, mid):
        with closing(self.connect()) as db:
            r = self._delivery(db, mid)
            return dict(r) if r else None

    def bind(self, tid, sid, peer, source="manual", *, question=None):
        require(
            ID.fullmatch(tid) and SESSION.fullmatch(peer) and peer not in (self.agent, "all"),
            "Invalid binding",
        )
        with self.tx() as db:
            require(self._sessions(db).get(sid, {}).get("role") == "worker", "Unregistered worker")
            old = self._binding(db, tid)
            if source != "manual" and old and (old["sid"] != sid or old["peer"] != peer):
                return False
            db.execute(
                "INSERT OR REPLACE INTO bindings VALUES(?,?,?,?,?,?,?)",
                (*self.scope, tid, sid, peer, source, time.time()),
            )
            if question:
                record_question(db, self.scope, question, tid, sid, peer)
        self.notify()
        return True

    def unbind(self, tid):
        with self.tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO bindings VALUES(?,?,?,'','','unbound',?)",
                (*self.scope, tid, time.time()),
            )
        self.notify()

    def owner(self, msg):
        with closing(self.connect()) as db:
            sessions = self._sessions(db)
            job = self._delivery(db, msg["id"])
            if not one_peer(msg, self.agent) or msg["from"] == self.agent:
                return ""
            if job and job["sid"] in sessions:
                return job["sid"]
            targets = explicit(msg, self.agent)
            if targets:
                return (
                    next(iter(targets)) if len(targets) == 1 and not targets - sessions.keys() else ""
                )
            b = self._binding(db, msg["thread_id"])
            return (
                b["sid"]
                if b and b["sid"] in sessions and b["peer"] == one_peer(msg, self.agent)
                else ""
            )

    def route(self, msg, live=()):
        with closing(self.connect()) as db:
            choice = self._route(db, msg, live)
            if choice and live:
                choice["_live"] = live
            return choice

    def _route(self, db, m, live):
        mid, tid = m["id"], m["thread_id"]
        if (
            not ID.fullmatch(mid)
            or not ID.fullmatch(tid)
            or m["from"] in (self.agent, "agent-mail-watch")
        ):
            return None
        if any(m.get(k) for k in ("is_archived", "is_acked", "is_replied")):
            return None
        peer = one_peer(m, self.agent)
        if not peer or invitation(m):
            return None
        # An answer to our question can be useful even when it asks for nothing.
        # Check only a verified local send, not a subject, repo hint or historical reply.
        quiet = not (m.get("expects_reply") or m.get("needs_reply") or m.get("priority") == "urgent")
        if quiet and m.get("reply_to") and m.get("type") in ("note", "status", "review.result"):
            q = question_for(db, self.scope, m, peer)
            if q:
                if stopped(db, self.scope, m["reply_to"]):
                    return None
                sid = q["sid"]
                binding = self._binding(db, tid)
                job = self._delivery(db, mid)
                if (
                    not binding or binding["sid"] != sid or binding["peer"] != peer
                    or explicit(m, self.agent) - {sid}
                    or self._sessions(db).get(sid, {}).get("role") != "worker"
                    or q["answer"] not in (None, mid)
                    or (job and (job["state"] != "busy" or job["sid"] != sid))
                    or m.get("is_read") or receipt(m)
                ):
                    return None
                return dict(session_id=sid, role="worker", reason="answer", source="sent")
        if quiet and m.get("type") in ("status", "note"):
            return None
        sessions = self._sessions(db)
        bound = self._binding(db, tid)
        if bound and sessions.get(bound["sid"], {}).get("replies_only"):
            return None
        sessions = {sid: cfg for sid, cfg in sessions.items() if not cfg.get("replies_only")}
        hub = next((k for k, v in sessions.items() if v["role"] == "router"), "")

        def pick(sid, why, source="auto"):
            if sid not in sessions:
                return None
            return dict(session_id=sid, role=sessions[sid]["role"], reason=why, source=source)

        job = self._delivery(db, mid)
        if job:
            if job["state"] in ("delegated", "busy"):
                return pick(job["sid"], job["reason"])
            return None
        targets = explicit(m, self.agent)
        if len(targets) > 1 or targets - set(sessions):
            return None
        target = next(iter(targets), "")
        b = bound
        owner = ""
        if b and b["source"] != "unbound":
            if b["peer"] != peer or b["sid"] not in sessions:
                return pick(hub, "ownership-conflict")
            owner = b["sid"]
        for field, value in (("owned_threads", tid), ("owned_plans", m.get("plan_id"))):
            if not value:
                continue
            owners = {s["session_id"] for s in live or () if value in s.get(field, [])}
            if owner:
                owners.add(owner)
            if len(owners) > 1:
                return pick(hub, "ownership-conflict")
            if owners:
                owner = next(iter(owners))
                if owner not in sessions:
                    return pick(hub, "ownership-conflict")
                break
        if target and target != hub:
            if owner and owner != target:
                return pick(hub, "ownership-conflict")
            return pick(target, "explicit", "explicit")
        sid = owner or context(m, sessions)
        if target == hub and target:
            # The intake can delegate an unambiguous original, never an explicit worker.
            if sid and sid != hub and peer:
                return pick(sid, "router-delegation", "router")
            return pick(hub, "explicit", "explicit")
        if owner:
            return pick(owner, field)
        return pick(sid, "context") if sid else pick(hub, "ambiguous-or-unmatched")

    def reserve(self, msg, choice):
        if not choice:
            return False
        mid = msg["id"]
        current = self.store.read_message(mid, agent_id=self.agent, mark_read=False)
        with self.tx() as db:
            actual = self._route(db, current, choice.get("_live", ()))
            if (
                not actual
                or actual["session_id"] != choice["session_id"]
                or actual["role"] != choice["role"]
                or actual["reason"] != choice["reason"]
            ):
                return False
            sid = actual["session_id"]
            if db.execute(
                "SELECT 1 FROM deliveries WHERE store=? AND agent=? AND tid=? AND mid!=? AND state IN ('reserved','busy','delegated')",
                (*self.scope, current["thread_id"], mid),
            ).fetchone():
                return False
            if actual["reason"] == "answer":
                reserve_answer(db, self.scope, mid, current["reply_to"])
            if actual["reason"] == "router-delegation" and actual["source"] == "router":
                hub = next(k for k, v in self._sessions(db).items() if v["role"] == "router")
                db.execute(
                    "INSERT OR IGNORE INTO delegations VALUES(?,?,?,?,?,?)",
                    (*self.scope, mid, hub, sid, time.time()),
                )
            db.execute(
                "INSERT OR REPLACE INTO deliveries VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    *self.scope,
                    mid,
                    current["thread_id"],
                    sid,
                    one_peer(current, self.agent),
                    actual["role"],
                    "reserved",
                    actual["reason"],
                    time.time(),
                ),
            )
        return True

    def ready(self, mid, sid):
        with closing(self.connect()) as db:
            job = self._delivery(db, mid)
            if (
                not job
                or job["state"] != "reserved"
                or sid != job["sid"]
                or sid not in self._sessions(db)
            ):
                return False
        current = self.store.read_message(mid, agent_id=self.agent, mark_read=False)
        if job["reason"] == "answer":
            return self._answer_pending(current, sid)
        return not any(current.get(k) for k in ("is_acked", "is_archived", "is_replied"))

    def _answer_pending(self, msg, sid):
        if any(msg.get(k) for k in ("is_read", "is_acked", "is_archived", "is_replied")):
            return False
        with closing(self.connect()) as db:
            if stopped(db, self.scope, msg.get("reply_to")):
                return False
            b = self._binding(db, msg["thread_id"])
            return bool(b and b["sid"] == sid and b["peer"] == one_peer(msg, self.agent))

    def finish(self, mid, outcome):
        require(outcome in ("delivered", "busy", "review", "handled"), "Unknown delivery outcome")
        wake = False
        with self.tx() as db:
            r = self._delivery(db, mid)
            if not r or r["state"] != "reserved":
                return False
            sid, reason = r["sid"], r["reason"]
            if outcome == "delivered" and r["role"] == "router":
                delegation = db.execute(
                    "SELECT worker FROM delegations WHERE store=? AND agent=? AND mid=?",
                    (*self.scope, mid),
                ).fetchone()
                if delegation and delegation[0] not in self._sessions(db):
                    outcome, reason = "review", "revoked"
                elif delegation:
                    sid = delegation[0]
                    outcome, reason, wake = "delegated", "router-delegation", True
                else:
                    outcome = "triaged"
            if outcome == "delivered" and r["peer"] and sid in self._sessions(db):
                b = self._binding(db, r["tid"])
                if not b or b["source"] == "unbound":
                    db.execute(
                        "INSERT OR REPLACE INTO bindings VALUES(?,?,?,?,?,'delivery',?)",
                        (*self.scope, r["tid"], sid, r["peer"], time.time()),
                    )
            db.execute(
                "UPDATE deliveries SET sid=?,state=?,role=?,reason=?,updated=? WHERE store=? AND agent=? AND mid=?",
                (sid, outcome, "worker" if wake else r["role"], reason, time.time(), *self.scope, mid),
            )
        if wake:
            self.notify()
        return True

    def delegate(self, mid, worker_sid, router_sid):
        require(ID.fullmatch(mid), "Full message ID required")
        m = self.store.read_message(mid, agent_id=self.agent, mark_read=False)
        require(
            one_peer(m, self.agent)
            and not any(m.get(k) for k in ("is_replied", "is_acked", "is_archived")),
            "Not an open direct message",
        )
        require(not explicit(m, self.agent) - {router_sid}, "Cannot redirect an explicit worker")
        with self.tx() as db:
            sessions = self._sessions(db)
            require(
                sessions.get(router_sid, {}).get("role") == "router"
                and sessions.get(worker_sid, {}).get("role") == "worker",
                "Wrong router or worker",
            )
            r = self._delivery(db, mid)
            require(
                r
                and r["sid"] == router_sid
                and r["role"] == "router"
                and r["state"] in ("reserved", "triaged"),
                "Original not awaiting router handoff",
            )
            require(r["reason"] != "ownership-conflict", "Resolve the thread conflict first")
            b = self._binding(db, m["thread_id"])
            require(
                not b
                or b["source"] == "unbound"
                or (b["sid"] == worker_sid and b["peer"] == one_peer(m, self.agent)),
                "Owner changed",
            )
            require(
                not db.execute(
                    "SELECT 1 FROM deliveries WHERE store=? AND agent=? AND tid=? AND mid!=? AND state IN ('reserved','busy','delegated')",
                    (*self.scope, m["thread_id"], mid),
                ).fetchone(),
                "Thread already in progress",
            )
            require(
                not db.execute(
                    "SELECT 1 FROM delegations WHERE store=? AND agent=? AND mid=?", (*self.scope, mid)
                ).fetchone(),
                "Already delegated",
            )
            db.execute(
                "INSERT INTO delegations VALUES(?,?,?,?,?,?)",
                (*self.scope, mid, router_sid, worker_sid, time.time()),
            )
            db.execute(
                "UPDATE deliveries SET sid=?,role='worker',state='delegated',reason='router-delegation',updated=? WHERE store=? AND agent=? AND mid=? AND state='triaged'",
                (worker_sid, time.time(), *self.scope, mid),
            )
        self.notify()

    def record_spawn(self, mid, worker_sid, *, workspace="", project="", repo="", keywords=()):
        """Register a newly spawned worker conversation, bind its thread, and mark the delivery handled."""
        require(ID.fullmatch(mid), "Full message ID required")
        require(SESSION.fullmatch(worker_sid), "Invalid Desktop session ID")
        m = self.store.read_message(mid, agent_id=self.agent, mark_read=False)
        tid = m["thread_id"]
        peer = one_peer(m, self.agent)
        ws_str = str(workspace or "").strip()
        if ws_str:
            try:
                ws_path = Path(ws_str).expanduser()
                ws_str = str(ws_path.resolve()) if ws_path.exists() else os.path.normpath(str(ws_path))
            except OSError:
                pass
        proj_name = str(project or "").strip() or (Path(ws_str).name if ws_str else "")
        info = dict(
            workspace=ws_str,
            project=proj_name,
            repo=str(repo or "").strip(),
            keywords=list(keywords),
        )
        now = time.time()
        with self.tx() as db:
            old = self._sessions(db)
            if worker_sid in old:
                require(old[worker_sid]["role"] == "worker", "Cannot overwrite router session")
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?,'desktop',1)",
                (*self.scope, worker_sid, "worker", json.dumps(info)),
            )
            if peer and ID.fullmatch(tid):
                db.execute(
                    "INSERT OR REPLACE INTO bindings VALUES(?,?,?,?,?,'router-spawn',?)",
                    (*self.scope, tid, worker_sid, peer, now),
                )
            existing = self._delivery(db, mid)
            if existing is None:
                db.execute(
                    "INSERT INTO deliveries VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*self.scope, mid, tid, worker_sid, peer, "worker", "handled", "router-spawn", now),
                )
            elif existing["state"] in ("reserved", "triaged", "busy", "delegated"):
                db.execute(
                    "UPDATE deliveries SET sid=?,role='worker',state='handled',reason='router-spawn',updated=? WHERE store=? AND agent=? AND mid=?",
                    (worker_sid, now, *self.scope, mid),
                )
        self.notify()
        return dict(session_id=worker_sid, thread_id=tid, msg_id=mid, peer=peer, **info)

    def reconcile(self):
        """A local direct reply or an ACK retires a deferred wake without editing mail."""
        with self.tx() as db:
            # A lost consumer may have queued the original. Never retry a stale reservation.
            db.execute(
                "UPDATE deliveries SET state='review',reason='expired-reservation',updated=? "
                "WHERE store=? AND agent=? AND state='reserved' AND updated<?",
                (time.time(), *self.scope, time.time() - 3600),
            )
            waiting = db.execute(
                "SELECT mid,sid,reason FROM deliveries WHERE store=? AND agent=? AND state IN ('busy','delegated')",
                self.scope,
            ).fetchall()
        for r in waiting:
            try:
                m = self.store.read_message(r[0], agent_id=self.agent, mark_read=False)
            except (AgentMailError, OSError):
                continue
            if (m.get("is_replied") or m.get("is_archived") or m.get("is_acked")
                    or (r["reason"] == "answer" and not self._answer_pending(m, r["sid"]))):
                with self.tx() as db:
                    db.execute(
                        "UPDATE deliveries SET state='handled',updated=? WHERE store=? AND agent=? AND mid=? AND state IN ('busy','delegated')",
                        (time.time(), *self.scope, r[0]),
                    )

    def status(self):
        with closing(self.connect()) as db:
            return dict(
                store_id=self.scope[0],
                agent=self.agent,
                sessions=self._sessions(db),
                bindings=[
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM bindings WHERE store=? AND agent=? AND sid!=''", self.scope
                    )
                ],
                deliveries=[
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM deliveries WHERE store=? AND agent=? ORDER BY updated DESC LIMIT 20",
                        self.scope,
                    )
                ],
            )


def verify_codex(sid, workspace):
    """Read a Desktop thread through a private stdio server. Never resume or enqueue."""
    import shutil
    from uuid import UUID
    from . import codex_transport

    if str(UUID(sid)) != sid:
        return False
    cli = os.environ.get("AMAIL_CODEX_BIN") or shutil.which("codex")
    require(cli, "Codex CLI unavailable")
    # Windows select() can only wait on sockets. Use the bounded pipe reader
    # shared with delivery, including when recording a question after a send.
    try:
        with codex_transport.stdio_server(cli) as server:
            thread = server.rpc("thread/read", threadId=sid, includeTurns=False)["thread"]
            return codex_transport.matches_thread(thread, sid, Path(workspace).resolve())
    except (RuntimeError, KeyError, TypeError) as exc:
        raise ValidationError("Cannot verify Desktop thread") from exc


def verify_agy(sid, workspace):
    """Verify an Antigravity Desktop conversation against its registered workspace."""
    if not workspace or not isinstance(workspace, str) or not workspace.strip():
        return False
    from . import agy_desktop

    return bool(agy_desktop.verify(sid, str(workspace)))


def verified_session(agent, workspace):
    sid = current_session(agent)
    require(SESSION.fullmatch(sid), "Run inside the owning Desktop session")
    if agent == "codex":
        valid = verify_codex(sid, workspace)
    else:
        import importlib.util

        script = Path(__file__).resolve().parents[1] / "skills/agent-mail/scripts/agy_autopilot_gate.py"
        spec = importlib.util.spec_from_file_location("agy_autopilot_gate", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        verify = getattr(module, "verify_desktop", None)
        valid = bool(verify and verify(sid, str(workspace)))
    require(valid, "Desktop session and workspace did not match")
    return sid


def after_send(store, msg, *, caller=None):
    """Use CLI environment or the MCP host's per-call identity, never mail arguments."""
    import sys

    agent = msg["from"]
    if store.mailbox or agent not in ENV:
        return
    sid = current_session(agent) if caller is None else caller
    if not isinstance(sid, str) or not SESSION.fullmatch(sid):
        return
    peer = one_peer(msg, agent)
    if not peer or not (store.tmp_dir / "desktop/desktop.sqlite3").is_file():
        return
    try:
        core = Desktop(store, agent)
        entry = core.sessions().get(sid)
        if not entry or entry["origin"] != "desktop" or entry["role"] != "worker":
            return
        if msg.get("reply_to") or msg["thread_id"] != msg["id"]:
            parent = store.read_message(msg.get("reply_to") or msg["thread_id"])
            if parent["thread_id"] != msg["thread_id"] or one_peer(parent, agent) != peer:
                return
            targets = explicit(parent, agent) if parent["from"] == peer else set()
            if targets and (targets != {sid} and core.owner(parent) != sid):
                return
        question = msg["id"] if msg.get("expects_reply") or msg["type"] in REPLY_REQUIRED_TYPES else None
        if entry.get("replies_only") and not question:
            return
        if caller is None:
            verified_session(agent, entry["workspace"])
        elif agent == "codex":
            if not verify_codex(sid, entry["workspace"]):
                return
        elif agent == "agy":
            if not verify_agy(sid, entry["workspace"]):
                return
        else:
            return
        if not core.bind(msg["thread_id"], sid, peer, source="sent", question=question):
            print("Mail saved. Existing Desktop binding retained.", file=sys.stderr)
    except Exception as exc:
        print(
            f"Mail saved. Desktop binding skipped ({type(exc).__name__}). Do not resend.",
            file=sys.stderr,
        )


def cli(store, args):
    agent = args.agent
    op = args.session_command
    if op == "register":
        require(agent in ENV and not store.mailbox, "Internal Desktop identity required")
        workspace = Path(args.workspace or os.getcwd()).resolve(strict=True)
        sid = verified_session(agent, workspace)
        require(not args.session_id or args.session_id == sid, "Cannot enroll another session")
        require(
            not args.owned_threads and not args.owned_plans and not args.resume_id,
            "Use session bind for an existing Desktop thread",
        )
        words = [w.strip() for arg in args.keywords for w in arg.split(",") if w.strip()]
        if not store.meta_path.exists():
            # A team mailbox can be mounted before the internal store exists.
            # Create the local registry only after verifying the caller.
            from .sync import _sync_lock

            require(not store.tmp_dir.is_symlink(), "Unsafe desktop state")
            with _sync_lock(store.home):
                if not store.meta_path.exists():
                    store.init()
        core = Desktop(store, agent)
        return core.register(sid, workspace, args.repo, words, args.role, replies_only=args.replies_only)
    if op == "spawn":
        require(agent == "agy", "session spawn is currently only supported for --as agy")
    core = Desktop(store, agent, readonly=op == "list")
    if op == "list":
        if args.message:
            require(ID.fullmatch(args.message), "Full message ID required")
            with closing(core.connect()) as db:
                job = core._delivery(db, args.message)
                require(job, "No local delivery for this message")
                delegation = db.execute(
                    "SELECT router,worker FROM delegations WHERE store=? AND agent=? AND mid=?",
                    (*core.scope, args.message),
                ).fetchone()
                return dict(delivery=dict(job), delegation=dict(delegation) if delegation else None)
        return core.status()
    if op == "unregister":
        core.unregister(args.session_id)
    elif op == "delegate":
        hub = core.hub()
        require(hub and current_session(agent) == hub, "Only the registered router can delegate")
        entry = core.sessions()[hub]
        verified_session(agent, entry["workspace"] or os.getcwd())
        core.delegate(args.message, args.to, hub)
    elif op == "bind":
        require(ID.fullmatch(args.thread), "Full internal thread ID required")
        root = store.read_message(args.thread)
        require(
            root["thread_id"] == args.thread and one_peer(root, agent) == args.peer, "Peer mismatch"
        )
        core.bind(args.thread, args.to, args.peer)
    elif op == "unbind":
        require(ID.fullmatch(args.thread), "Full internal thread ID required")
        core.unbind(args.thread)
    elif op == "spawn":
        require(agent == "agy", "session spawn is currently only supported for --as agy")
        require(ID.fullmatch(args.message), "Full message ID required")
        msg = store.read_message(args.message, agent_id=agent, mark_read=False)
        from . import project_router

        try:
            proj_info = project_router.resolve_target_project(
                args.project,
                registry_path=getattr(args, "registry_path", None),
                projects_dir=getattr(args, "projects_dir", None),
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        proj_id = proj_info["project_id"]
        proj_name = proj_info["project_name"]
        subject = " ".join(str(msg.get("subject") or args.message).split())[:60]
        title = f"[{proj_name}] {subject}"
        prompt = project_router.build_project_prompt(msg, proj_info, agent, store.home)
        create_res = project_router.create_conversation_in_project(
            proj_id,
            prompt,
            title=title,
            model=str(getattr(args, "model", "") or ""),
        )
        require(
            create_res.get("ok") and create_res.get("conversation_id"),
            create_res.get("error") or f"CreateConversation failed ({create_res.get('status') or 'error'})",
        )
        new_cid = str(create_res["conversation_id"])
        core.record_spawn(
            args.message,
            new_cid,
            workspace=proj_info.get("agy_project_dir") or proj_info.get("folder_path") or "",
            project=proj_name,
            repo=str(msg.get("repo") or ""),
        )
        return {
            "ok": True,
            "conversation_id": new_cid,
            "project_id": proj_id,
            "project_name": proj_name,
            "thread_id": msg["thread_id"],
            "msg_id": msg["id"],
        }
    return {"ok": True, "agent": agent, "operation": op}
