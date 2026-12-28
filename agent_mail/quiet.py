"""Local Desktop digest. Only identifiers are staged. Mail stays in its original store."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from . import desktop, discovery, invitations
from . import mailboxes as mb
from .models import parse_iso
from .store import AgentMailError, MailStore, ValidationError, _build_reply_lookup

DAY = 86400
SCHEMA = """CREATE TABLE IF NOT EXISTS quiet_mail(
    store TEXT, identity TEXT, mid TEXT, agent TEXT, sid TEXT, created REAL,
    offered REAL, PRIMARY KEY(store,identity,mid))"""
ERRORS = (OSError, ValueError, KeyError, sqlite3.Error, AgentMailError)


def _key(store):
    return json.loads(store.meta_path.read_text())["store_id"]


def _route(store, identity, msg, sessions):
    if store.mailbox:
        from . import team_desktop

        _, cfg = team_desktop._config(store.mailbox, identity)
        if not cfg or store.mailbox.get("observe"):
            return ""
        hub = team_desktop.router(sessions, cfg)
        if (
            msg["id"] in cfg["initial_ids"]
            or parse_iso(msg["created_at"]).timestamp()
            < int(cfg["since"] * 1000) / 1000
        ):
            return ""
    else:
        hub = next((s for s, v in sessions.items() if v["role"] == "router"), "")
    target = desktop.explicit(msg, identity)
    if target:
        if store.mailbox or len(target) != 1:
            return ""
        sid = next(iter(target))
        return sid if sid in sessions and not sessions[sid].get("replies_only") else ""
    clean = dict(msg, subject=msg["subject"].removeprefix(invitations.PREFIX))
    workers = {s: m for s, m in sessions.items() if not m.get("replies_only")}
    return desktop.context(clean, workers) or hub


def _eligible(msg, identity):
    return (
        msg["from"] not in (identity, "agent-mail-watch")
        and (
            msg["to"] == [identity]
            or ("@" not in identity and desktop.one_peer(msg, identity) == msg["from"])
        )
        and not msg.get("cc")
        and not msg.get("expects_reply")
        and msg["id"] == msg["thread_id"]
        and not msg.get("reply_to")
        and not any(
            msg.get(k) for k in ("is_read", "is_archived", "is_acked", "is_replied")
        )
    )


def stage(store, identity, inbox):
    """Piggyback on existing inbox scans. Failure must not affect direct delivery."""
    agent = identity.split("@")[0]
    if not store.mailbox and store.home != (Path.home() / ".agent_mail").resolve():
        return
    if agent not in desktop.ENV:
        return
    try:
        from .team_desktop import registry

        if store.mailbox:
            from .team_delivery import active_addresses

            peers = active_addresses(store)
        else:
            peers = invitations.LOCAL
        rows = []
        sessions = None
        now = time.time()
        for msg in inbox:
            if msg["from"] not in peers or not _eligible(msg, identity):
                continue
            created = parse_iso(msg["created_at"]).timestamp()
            if not desktop.invitation(msg) and (
                desktop.receipt(msg)
                or not now - DAY <= created <= now + 120
                or msg["type"] not in ("note", "status")
                or msg.get("needs_reply")
                or msg.get("priority") == "urgent"
            ):
                continue
            if sessions is None:
                sessions = registry(agent).sessions()
            sid = _route(store, identity, msg, sessions)
            if sid:
                rows.append((msg["id"], sid, created))
        if not rows and not discovery.path().is_file():
            return
        key = (_key(store), identity)
        with discovery.database(fast=discovery.path().is_file()) as db:
            db.execute(SCHEMA)
            old = {
                r["mid"]: r["sid"]
                for r in db.execute(
                    "SELECT mid,sid FROM quiet_mail WHERE store=? AND identity=? AND offered IS NULL",
                    key,
                )
            }
            for mid, sid, created in rows:
                if old.pop(mid, None) != sid:
                    db.execute(
                        "INSERT INTO quiet_mail VALUES(?,?,?,?,?,?,NULL) "
                        "ON CONFLICT(store,identity,mid) DO UPDATE SET sid=excluded.sid "
                        "WHERE offered IS NULL",
                        (*key, mid, agent, sid, created),
                    )
            db.executemany(
                "DELETE FROM quiet_mail WHERE store=? AND identity=? AND mid=?",
                [(*key, mid) for mid in old],
            )
    except ERRORS:
        return


def _open(view, identities, now, messages=None):
    children = defaultdict(list)
    roots = []
    peers = invitations.LOCAL
    if view.mailbox:
        from .team_delivery import active_addresses

        peers = active_addresses(view)
    for item in view._iter_messages() if messages is None else messages:
        if not invitations._valid(item):
            continue
        if item.reply_to:
            children[item.reply_to].append(item)
        elif item.to[0] in identities and item.from_agent in peers:
            roots.append(item)
    for item in roots:
        try:
            state = invitations.project(item, children[item.id], item.to[0], now)
            if state["state"] == "open":
                yield item, state
        except (ValidationError, ValueError, OverflowError):
            continue


def _source(key, identity):
    if "@" not in identity:
        store = MailStore(Path.home() / ".agent_mail")
        mb.require(_key(store) == key, "Store changed")
        return store, store, "内部"
    from .team_delivery import VerifiedInbox

    box = next(
        (
            b
            for b in mb.entries().values()
            if b["store_id"] == key
            and b["enabled"]
            and not b.get("observe")
            and mb.team(b)
        ),
        None,
    )
    mb.require(box and identity in mb.senders(box), "Mailbox disabled")
    store = mb.open_box(box)
    return store, VerifiedInbox(store, identity), box["alias"]


def take(db, agent, sid, now, limit):
    """Recheck local authorization, current mail and invitation lifecycle before offering."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quiet_mail'"
    ).fetchone():
        return []
    rows = db.execute(
        "SELECT * FROM quiet_mail WHERE agent=? AND sid=? AND offered IS NULL "
        "ORDER BY created,mid LIMIT 12",
        (agent, sid),
    ).fetchall()
    if not rows:
        return []
    from .team_desktop import registry

    sessions = registry(agent).sessions()
    notes, sources = [], {}
    for row in rows:
        key, identity, mid = row["store"], row["identity"], row["mid"]
        try:
            if (key, identity) not in sources:
                store, view, alias = _source(key, identity)
                roots = {m.id for m, _ in _open(view, [identity], now)}
                peers = invitations.LOCAL
                if view.mailbox:
                    from .team_delivery import active_addresses

                    peers = active_addresses(view)
                sources[key, identity] = store, view, alias, roots, peers
            store, view, alias, roots, peers = sources[key, identity]
            msg = view.read_message(mid, agent_id=identity, mark_read=False)
            valid = (
                _eligible(msg, identity)
                and msg["from"] in peers
                and _route(store, identity, msg, sessions) == sid
                and (
                    mid in roots
                    if desktop.invitation(msg)
                    else now - row["created"] <= DAY
                )
                and (
                    view is store
                    or (
                        view.unchanged(mid)
                        and _eligible(
                            store.read_message(mid, agent_id=identity, mark_read=False),
                            identity,
                        )
                    )
                )
            )
        except ERRORS:
            # A disabled or replaced mailbox cannot obstruct other queues.
            # A subsequent authorized scan can stage the ID again.
            valid = False
        if not valid:
            db.execute(
                "DELETE FROM quiet_mail WHERE store=? AND identity=? AND mid=?",
                (key, identity, mid),
            )
            continue
        db.execute(
            "UPDATE quiet_mail SET offered=? WHERE store=? AND identity=? AND mid=?",
            (now, key, identity, mid),
        )
        notes.append(
            [
                "邀请" if mid in roots else "话题",
                alias,
                mid,
                msg["subject"].removeprefix(invitations.PREFIX)[:80],
            ]
        )
        if len(notes) == limit:
            break
    return notes


def alerts(view, identities, alias, now=None):
    """Read-only owner view. An offer is not a read receipt, ACK or acceptance."""
    now = time.time() if now is None else now
    try:
        messages = list(view._iter_messages())
        roots = [
            (m, s)
            for m, s in _open(view, identities, now, messages)
            if now - parse_iso(m.created_at).timestamp() >= DAY
        ]
        if not roots:
            return []
        seen = set()
        if discovery.path().is_file() and not discovery.path().is_symlink():
            from contextlib import closing

            with closing(
                sqlite3.connect(
                    discovery.path().as_uri() + "?mode=ro", uri=True, timeout=0.08
                )
            ) as db:
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='quiet_mail'"
                ).fetchone():
                    seen.update(
                        db.execute(
                            "SELECT identity,mid FROM quiet_mail WHERE store=? "
                            "AND offered IS NOT NULL",
                            (_key(view),),
                        )
                    )
        result = []
        replies = _build_reply_lookup(messages)
        hidden = {}
        for m, state in roots:
            identity = m.to[0]
            if view.mailbox and identity not in view.local:
                continue
            if (identity, m.id) in seen:
                continue
            if identity not in hidden:
                hidden[identity] = set().union(*view._load_merged_cursor(identity))
            if m.id not in hidden[identity] and not replies.is_replied(m, identity):
                result.append(
                    {
                        "id": m.id,
                        "identity": identity,
                        "alias": alias,
                        "subject": state["subject"][:160],
                        "sender": m.from_agent,
                        "created": m.created_at,
                    }
                )
        return result
    except ERRORS:
        return []
