"""Short replies and ID-based receipts for an explicitly selected identity."""

import json
import os
import subprocess
from contextlib import closing

from . import desktop, mailboxes as mb, outgoing
from .exchange import Exchange, digest
from .frontmatter import parse_frontmatter
from .models import Message
from .store import AgentMailError, message_requires_reply
from .sync import SyncError, _run_git, _sync_lock

BRIEF_ORIGINAL_LIMIT = 1600


def identity(explicit):
    configured = os.environ.get("AGENT_MAIL_AGENT", "").strip()
    mb.require(not configured or not explicit or explicit == configured, "Identity mismatch")
    agent = explicit or configured
    mb.require(agent, "Set --as or AGENT_MAIL_AGENT")
    return agent


def require_sender(agent):
    mb.require(agent in ("codex", "agy", "cc"), "Use a named internal agent")


def _remote(store):
    if not (store.home / ".git").is_dir():
        return ""
    return _run_git(store.home, ["remote", "get-url", "origin"], check=False).stdout.strip()


def _local_delivery(store, mid):
    """A read-only query can report a cached Git observation, never a fresh receipt."""
    if not _remote(store):
        return "local"
    item, path = store._resolve_message(mid)
    mb.require(item.id == mid and not path.is_symlink()
               and len(list(store.messages_dir.glob(mid + "_*.md"))) == 1, "Ambiguous message ID")
    rel = str(path.relative_to(store.home))
    if _run_git(store.home, ["rev-parse", "--verify", outgoing.REF], check=False).returncode:
        return "pending"
    cached = outgoing.git(store.home, "ls-tree", outgoing.REF, "--", rel)
    if not cached:
        return "pending"
    return "cached" if cached.split()[2] == outgoing.git(store.home, "hash-object", "--", rel) else "review"


def _remote_reply(store, agent, parent):
    """Check replies published by another device since this checkout last pulled."""
    remote = _remote(store)
    if not remote:
        return None
    outgoing.verify_target(store.home, remote)
    try:
        outgoing.git(store.home, "fetch", "origin", "main")
    except SyncError:
        # An explicit offline send may still be saved locally for reconciliation.
        return None
    changed = outgoing.git(store.home, "diff", "--name-only", "--no-renames", "HEAD", "FETCH_HEAD",
                           "--", "messages").splitlines()
    for rel in changed:
        if not rel.startswith("messages/") or not outgoing.NAME.fullmatch(rel[9:]):
            continue
        raw = outgoing.git(store.home, "show", "FETCH_HEAD:" + rel)
        meta, body = parse_frontmatter(raw)
        item = Message.from_dict(meta, body=body)
        if item.from_agent == agent and item.reply_to == parent["id"]:
            mb.require(item.thread_id == parent.get("thread_id", parent["id"])
                       and item.to == [parent["from"]] and not item.cc
                       and rel.startswith("messages/" + item.id + "_"), "Conflicting remote reply")
            return item.id
    return None


def _session_state(store, agent, msg, *, brief=False):
    """Validate explicit targets and any local delegation against the current caller."""
    sid = desktop.current_session(agent) if agent in desktop.ENV else ""
    targets = desktop.explicit(msg, agent)
    if agent not in desktop.ENV or not (store.tmp_dir / "desktop/desktop.sqlite3").exists():
        return "open" if not targets or targets == {sid} else "wrong-session"
    core = desktop.Desktop(store, agent, readonly=True)
    with closing(core.connect()) as db:
        job = core._delivery(db, msg["id"])
        bound = core._binding(db, msg["thread_id"])
        sessions = core._sessions(db)
        caller = sessions.get(sid, {})
        if bound and bound["source"] != "unbound":
            if bound["sid"] != sid or bound["peer"] != msg["from"] or sid not in sessions:
                return "wrong-session"
        if not job:
            if targets and targets != {sid}:
                return "wrong-session"
            if caller.get("role") == "router" or caller.get("replies_only"):
                return "read-only"
            return "open"
        if (job["sid"] != sid or job["peer"] != msg["from"] or job["tid"] != msg["thread_id"]
                or caller.get("role") != job["role"]):
            return "wrong-session"
        target = sid
        if job["reason"] == "router-delegation":
            delegation = db.execute(
                "SELECT router,worker FROM delegations WHERE store=? AND agent=? AND mid=?",
                (*core.scope, msg["id"]),
            ).fetchone()
            if not delegation or delegation["worker"] != sid:
                return "wrong-session"
            target = delegation["router"]
            if sessions.get(target, {}).get("role") != "router":
                return "wrong-session"
        if targets and targets != {target}:
            return "wrong-session"
        if job["reason"] == "answer":
            if brief:
                question = desktop.question_for(db, core.scope, msg, job["peer"])
                if (not bound or bound["sid"] != sid or job["role"] != "worker"
                        or job["state"] not in ("reserved", "busy", "delivered")
                        or not question or question["sid"] != sid or question["answer"] != msg["id"]
                        or desktop.stopped(db, core.scope, msg["reply_to"])):
                    return "wrong-session"
            return "notice"
        if (job["role"] != "worker" or caller.get("replies_only")
                or job["state"] not in ("reserved", "delivered")):
            return "read-only"
        return "open"


def _pending(store, agent):
    queue = store.tmp_dir / "outbox.json"
    pending = json.loads(queue.read_text()) if queue.exists() else {}
    intent = mb.read_intent(store)
    if intent and intent[1].is_file():
        mid, _, expected = intent
        mb.require(pending.get(mid, expected) == expected, "Conflicting send intent")
        pending[mid] = expected
    transport = Exchange(store.mailbox, store)
    for mid, expected in pending.items():
        mb.require(mb.ID.fullmatch(mid), "Invalid pending ID")
        paths = list(store.messages_dir.glob(mid + "_*.md"))
        mb.require(len(paths) == 1 and not paths[0].is_symlink(), "Ambiguous pending ID")
        raw = paths[0].read_bytes()
        mb.require(digest(raw) == expected, "Pending bytes changed")
        candidate = transport.validate("messages/" + paths[0].name, raw)
        if candidate.from_agent == agent:
            yield candidate


def _external(store, agent, mid, *, brief=False):
    from .team_delivery import VerifiedInbox

    box = store.mailbox
    mb.require(mb.team(box) and agent in mb.senders(box), "Select an active team identity")
    view = VerifiedInbox(store, agent)
    result = mb.tag(box, {"id": mid, "as": agent})
    pending = {item.id: item for item in _pending(store, agent)}
    if mid not in view.messages:
        # A lost push acknowledgment is still pending. Never expose a raw
        # incoming message or use an unverified file as a reply parent.
        mb.require(mid in pending, "Message outside verified inbox")
        return dict(result, delivery="pending", reply_to=pending[mid].reply_to,
                    next="Sync this ID, do not resend")
    msg = view.read_message(mid, agent_id=agent)
    if msg["from"] == agent:
        return dict(result, delivery="verified", to=msg["to"], reply_to=msg.get("reply_to"))
    replies = _replies(view, msg, agent)
    for candidate in pending.values():
        if (candidate.reply_to == mid and candidate.thread_id == msg["thread_id"]
                and candidate.to == [msg["from"]] and candidate.id not in view.messages):
            replies[candidate.id] = "pending"
    result.update(_summary(msg, replies))
    result["state"] = "answered" if replies else "read-only"
    if brief:
        mb.require(view.unchanged(mid) and msg["to"] == [agent] and not msg.get("cc")
                   and not msg.get("target_session"), "Verified direct team reply required")
        return _brief(result)
    return result


def _replies(store, msg, agent):
    return {
        item.id: ("verified" if store.mailbox else _local_delivery(store, item.id))
        for item in store._iter_messages()
        if item.reply_to == msg["id"] and item.thread_id == msg["thread_id"]
        and item.from_agent == agent and item.to == [msg["from"]] and not item.cc
    }


def _summary(msg, replies):
    fields = ("id", "from", "to", "target_session", "type", "thread_id", "reply_to",
              "subject", "body", "repo", "branch", "commit", "touched_files", "plan_id", "priority")
    result = {key: msg.get(key) for key in fields}
    if msg["thread_id"] == msg["id"]:
        del result["thread_id"]
    result.update(read=msg["is_read"], ack=msg["is_acked"], archived=msg["is_archived"],
                  needs_reply=msg["needs_reply"] and not replies, replies=replies)
    return result


def _brief(result):
    mb.require(desktop.ID.fullmatch(result.get("reply_to") or ""), "Direct reply required")
    fields = ("id", "from", "to", "reply_to", "state", "body")
    item = {key: result[key] for key in fields}
    item.update((key, True) for key in ("read", "ack", "archived") if result[key])
    return item


def _original(store, agent, msg):
    mid = msg["reply_to"]
    try:
        paths = list(store.messages_dir.glob(mid + "_*.md"))
        if len(paths) != 1 or paths[0].is_symlink():
            return None
        parent = store._load_message_file(paths[0])
        if (parent.id != mid or parent.from_agent != agent or parent.thread_id != msg["thread_id"]
                or desktop.one_peer(parent.to_dict(), agent) != msg["from"]
                or not message_requires_reply(parent, msg["from"])):
            return None
        title = parent.subject.strip()
        body = parent.body.rstrip("\n")
        if not body.strip():
            return title
        if title and not body.startswith(title):
            return title + "\n" + body
        return body
    except (OSError, ValueError, TypeError, AgentMailError):
        return None


def check(store, agent, mid, *, brief=False):
    mb.require(desktop.ID.fullmatch(mid), "Full message ID required")
    if store.mailbox:
        return _external(store, agent, mid, brief=brief)
    store.require_internal_home()
    require_sender(agent)
    msg = store.read_message(mid, agent_id=agent)
    paths = list(store.messages_dir.glob(mid + "_*.md"))
    mb.require(msg["id"] == mid and len(paths) == 1 and not paths[0].is_symlink(), "Ambiguous message ID")
    if msg["from"] == agent:
        return {"id": mid, "to": msg["to"], "reply_to": msg.get("reply_to"),
                "delivery": _local_delivery(store, mid)}
    mb.require(desktop.one_peer(msg, agent) and desktop.ID.fullmatch(msg["thread_id"]),
               "Direct message to this identity required")
    state = _session_state(store, agent, msg, brief=brief)
    if brief and state != "notice":
        return {"id": mid, "state": "wrong-session"}
    if state == "wrong-session":
        # An owner-directed review gives only this worker a read-only view
        # of this exact message. It never rebinds the thread or opens answer().
        from .review_sessions import can_preview
        if not can_preview(store, agent, msg):
            return {"id": mid, "state": state}
        state = "read-only"
    replies = {} if brief and not msg["is_replied"] else _replies(store, msg, agent)
    result = _summary(msg, replies)
    result["refs"] = msg.get("refs")
    if replies:
        result["state"] = "answered"
    elif msg["is_replied"] or msg["is_acked"] or msg["is_archived"]:
        result["state"] = "closed"
    elif desktop.receipt(msg) or (msg["type"] == "status" and not msg["needs_reply"]):
        result["state"] = "notice"
    else:
        result["state"] = state
    if brief:
        item = _brief(result)
        original = None if msg["is_archived"] else _original(store, agent, msg)
        if not original:
            return dict(item, original_unavailable=True)
        item["original"] = original[:BRIEF_ORIGINAL_LIMIT]
        if len(original) > BRIEF_ORIGINAL_LIMIT:
            item["original_truncated"] = True
        return item
    return result


def receipt(store, msg):
    """After persistence always return the original ID, even on transport failure."""
    result = {key: msg.get(key) for key in ("id", "reply_to", "to")}
    if store.mailbox:
        result.update(mailbox=msg["mailbox"], store_id=msg["store_id"], delivery=msg["delivery"])
        if msg["delivery"] != "verified":
            result.update(error=msg.get("error"), next="Refresh this mailbox, do not resend")
        return result
    desktop.after_send(store, msg)
    try:
        remote = _remote(store)
        if not remote:
            return dict(result, delivery="local")
        outgoing.sync_once(store.home, remote)
        # Confirm the actual remote after a push. Do not infer success from
        # an old tracking ref or from the exit status of the push alone.
        with _sync_lock(store.home):
            outgoing.verify_target(store.home, remote)
            outgoing.git(store.home, "fetch", "origin", "main")
            if _local_delivery(store, msg["id"]) == "cached":
                return dict(result, delivery="verified")
    except (AgentMailError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result["error"] = type(exc).__name__
    return dict(result, delivery="pending", next="Sync and check this ID, do not resend")


def answer(store, agent, mid, body):
    require_sender(agent)
    mb.require(body.strip(), "Reply body required")
    mb.require(not store.mailbox, "External mail requires explicit approval and the scoped client")
    # Serialize the final check and append. A second caller sees the first
    # reply even if its push has yet to finish. Release before network I/O.
    with _sync_lock(store.home):
        current = check(store, agent, mid)
        if current.get("state") == "answered":
            replies = current["replies"]
            mb.require(len(replies) == 1, "Multiple replies need review")
            original, status = next(iter(replies.items()))
            return {"id": original, "reply_to": mid, "state": "existing", "delivery": status}
        mb.require(current.get("state") == "open", "Reply blocked. Check the original ID.")
        existing = _remote_reply(store, agent, current)
        if existing:
            return {"id": existing, "reply_to": mid, "state": "existing", "delivery": "verified"}
        msg = store.send_message(agent, None, "", body, reply_to=mid)
    return receipt(store, msg)
