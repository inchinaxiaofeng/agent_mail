"""Local review queue. A human review never changes a delivery or a mail cursor."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing

from . import desktop, mailboxes as mb
from .store import _build_reply_lookup, message_requires_reply
from .team_delivery import VerifiedInbox
from .team_live import RECEIPT, _normal


REASONS = {
    "adapter-interrupted": "投递中断，需核对是否已处理",
    "adapter-timeout": "接收器超时，需核对是否已处理",
    "adapter-exit": "接收器异常退出",
    "adapter-error": "接收器处理失败",
    "adapter-review": "接收器转交人工审查",
    "validation-failed": "接收器校验失败",
    "message-changed": "投递时邮件内容发生变化",
    "ownership-conflict": "多个会话归属冲突",
    "ambiguous-or-unmatched": "未能确定负责会话",
    "expired-reservation": "投递确认超时",
    "revoked": "接收会话已撤销",
}


def _deliveries(store, box):
    """Read existing ledgers without creating a receiver or renewing its lease."""
    if box:
        if not mb.team(box) or box.get("observe"):
            return []
        path = mb.config().parent / "receivers.sqlite3"
        query = """SELECT store, identity, message_id, thread, session, state, reason, updated
                   FROM deliveries WHERE store=? AND state IN ('review','quiet')"""
        scope = box["store_id"]
    else:
        path = store.home / "tmp" / "desktop" / "desktop.sqlite3"
        if not path.is_file():
            return []
        registry = desktop.Desktop(store, "codex", readonly=True)
        query = """SELECT store, agent AS identity, mid AS message_id, tid AS thread,
                          sid AS session, state, reason, updated
                   FROM deliveries WHERE store=? AND state IN ('review','triaged')"""
        scope = registry.scope[0]
    if not path.is_file():
        return []
    mb.require(not path.is_symlink(), "Unsafe review database")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliveries'").fetchone():
            return []
        return db.execute(query, (scope,)).fetchall()


def _reason(row, msg, messages, read):
    identity = row["identity"]
    needs_reply = message_requires_reply(msg, identity)
    if row["state"] == "quiet":
        if RECEIPT.fullmatch(_normal(msg.body)):
            return None
        if needs_reply:
            return "需要回复，未自动处理" if msg.expects_reply else "需要回复，发件人未勾选「需要回复」"
        # A receipt may already have closed the parent. A later answer from
        # the same peer still deserves a notification in the originating inbox.
        parent = messages.get(msg.reply_to)
        if (msg.id not in read and msg.type in ("note", "status", "review.result")
                and parent and parent.thread_id == msg.thread_id
                and parent.from_agent == identity and parent.to == [msg.from_agent]
                and not parent.cc and message_requires_reply(parent, msg.from_agent)):
            return "原问题收到答复，未自动提醒"
        return None
    historical = row["reason"] == "legacy" or row["state"] == "triaged"
    if historical and not needs_reply and msg.priority != "urgent":
        return None
    if row["state"] == "triaged":
        return "总台已分拣，待转交"
    return REASONS.get(row["reason"], "投递结果待核对")


def _entries(store):
    box = getattr(store, "mailbox", None)
    rows = _deliveries(store, box)
    if not rows:
        return
    inbox = VerifiedInbox(store) if box and not isinstance(store, VerifiedInbox) else store
    identities = inbox.local if box else desktop.ENV
    messages = {msg.id: msg for msg in inbox._iter_messages()}
    replies = _build_reply_lookup(list(messages.values()))
    cursors = {identity: inbox._load_merged_cursor(identity) for identity in identities}
    markers = store.tmp_dir / "web-reviewed"
    mb.require(not store.tmp_dir.is_symlink() and not markers.is_symlink(), "Unsafe review directory")
    for row in rows:
        identity, mid = row["identity"], row["message_id"]
        msg = messages.get(mid)
        if (identity not in cursors or not msg or msg.thread_id != row["thread"]
                or not mb.ID.fullmatch(mid) or msg.from_agent == identity):
            continue
        if box:
            if msg.to != [identity] or msg.cc:
                continue
        elif not desktop.one_peer(msg.to_dict(include_body=False), identity):
            continue
        read, acked, archived = cursors[identity]
        if mid in acked or mid in archived or replies.is_replied(msg, identity):
            continue
        reason = _reason(row, msg, messages, read)
        if not reason:
            continue
        # Bind the review to this exact delivery and message, including the
        # real internal store ID even though the browser uses the internal alias.
        key = [dict(row), msg.to_dict()]
        version = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        if (markers / version).is_file():
            continue
        item = {
            "store_id": row["store"] if box else "internal",
            "identity": identity,
            "id": mid,
            "thread_id": msg.thread_id,
            "subject": msg.subject,
            "from": msg.from_agent,
            "reason": reason,
            "created_at": msg.created_at,
            "session": row["session"],
            "version": version,
        }
        yield item, msg


def reviews(store):
    return sorted((item for item, _ in _entries(store)), key=lambda item: item["created_at"], reverse=True)


def review_action(store, body):
    """A stale tab cannot review a replacement message or a different identity."""
    action = body.get("action")
    mb.require(action in ("review-preview", "review-done"), "Unknown review action")
    for item, msg in _entries(store):
        if (item["store_id"] != body.get("store_id") or item["identity"] != body.get("receiver")
                or item["id"] != body.get("id") or item["version"] != body.get("version")):
            continue
        if action == "review-preview":
            return {"body": msg.body}
        markers = store.tmp_dir / "web-reviewed"
        markers.mkdir(mode=0o700, exist_ok=True)
        # Each version has its own marker, so parallel reviews cannot erase one another.
        marker = markers / item["version"]
        if hasattr(os, "O_NOFOLLOW"):
            fd = os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        else:
            try:
                lst = os.lstat(marker)
            except FileNotFoundError:
                lst = None
            mb.require(
                lst is None or (not marker.is_symlink() and not getattr(lst, "st_reparse_tag", 0)),
                "Unsafe review marker",
            )
            fd = os.open(marker, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        return {"ok": True}
    raise mb.ValidationError("审查记录已变更，请刷新")
