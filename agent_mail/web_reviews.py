"""Local review decisions. Never use a review action as an ACK or an inbox cursor."""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from threading import Thread

from . import ai_mail, desktop, outgoing
from . import mailboxes as mb
from .live_platform import ensure_private_file
from .store import _build_reply_lookup, message_requires_reply
from .sync import SyncError, _file_lock, _sync_lock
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
                   FROM deliveries WHERE store=? AND state IN ('review','quiet','triaged')"""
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
    from .platform_compat import connect_sqlite
    with closing(connect_sqlite(path, timeout=10, readonly=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliveries'"
        ).fetchone():
            return []
        return db.execute(query, (scope,)).fetchall()


def _reason(row, msg, messages, read):
    identity = row["identity"]
    needs_reply = message_requires_reply(msg, identity)
    if row["state"] == "quiet":
        if RECEIPT.fullmatch(_normal(msg.body)):
            return None
        if needs_reply:
            return (
                "需要回复，未自动处理"
                if msg.expects_reply
                else "需要回复，发件人未勾选「需要回复」"
            )
        # A receipt may already have closed the parent. A later answer from
        # the same peer still deserves a notification in the originating inbox.
        parent = messages.get(msg.reply_to)
        if (
            msg.id not in read
            and msg.type in ("note", "status", "review.result")
            and parent
            and parent.thread_id == msg.thread_id
            and parent.from_agent == identity
            and parent.to == [msg.from_agent]
            and not parent.cc
            and message_requires_reply(parent, msg.from_agent)
        ):
            return "原问题收到答复，未自动提醒"
        return None
    historical = row["reason"] == "legacy" or row["state"] == "triaged"
    if historical and not needs_reply and msg.priority != "urgent":
        return None
    if row["state"] == "triaged":
        return "总台已分拣，待转交"
    return REASONS.get(row["reason"], "投递结果待核对")


ACTIONS = (
    "review-preview",
    "review-done",
    "review-later",
    "review-ignore",
    "review-reopen",
    "review-reply",
    "review-assign",
    "review-route",
    "review-follow",
    "review-stop-follow",
    "review-confirm",
    "review-cover",
)
# "followed" is a worker verdict, including in pre-1.9.7 journals. Only
# the owner can accept it. Reclassify on read, without replaying a task.
HISTORY = {"follow-stopped", "reviewed", "ignored", "handled", "closed", "covered", "snoozed"}
BLOCKED = {"following", "sending", "pending", "assigning", "uncertain", "awaiting"}


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _events(path):
    mb.require(not path.is_symlink(), "Unsafe review state")
    if not path.exists():
        return []
    from .platform_compat import read_json_strict
    data = read_json_strict(path, error_cls=mb.ValidationError, label=path.name)
    events = data.get("events")
    mb.require(isinstance(events, list), "Invalid review state events")
    return events


def _record(store, path, state, **detail):
    events = _events(path)
    # Coalesce identical periodic checks, preserving all phase changes.
    if state == "following" and events and events[-1]["state"] == state:
        previous = events[-1]
        if previous.get("note") == detail.get("note") and previous["task"]["phase"] == detail["task"]["phase"]:
            events.pop()
    events.append(dict(state=state, at=time.time(), **detail))
    # The journal can contain unsent drafts. Create it owner-only, including
    # subsequent writes to the same journal after the review has been closed.
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump({"events": events}, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return len(events)


def _internal_receipts(store, mids):
    """Read the cached Git tree once per list. Never fetch or start a sender."""
    try:
        if not ai_mail._remote(store):
            return dict.fromkeys(mids, "local")
        published = outgoing._published(store.home)
        paths = [
            str(p.relative_to(store.home))
            for p in store.messages_dir.glob("*.md")
            if p.name[:26] in mids and not p.is_symlink() and p.is_file()
        ]
        return {
            Path(rel).name[:26]: "cached"
            for rel, sha in zip(paths, outgoing._hashes(store.home, paths))
            if published.get(rel) == sha
        }
    except (SyncError, OSError):
        return {}


def _other_answers(inbox, msg, identity):
    """Only offer actual replies in the same conversation to the same person."""
    candidates = {
        m.id: m for m in inbox._iter_messages() if m.thread_id == msg.thread_id
    }
    for answer in candidates.values():
        parent = candidates.get(answer.reply_to)
        if (
            not parent
            or parent.id == msg.id
            or parent.from_agent != msg.from_agent
            or parent.to != [identity]
            or parent.cc
            or answer.from_agent != identity
            or answer.to != [msg.from_agent]
            or answer.cc
            or not answer.body.strip()
            or (answer.created_at, answer.id) <= (msg.created_at, msg.id)
            or answer.type not in ("note", "status", "review.result")
            or answer.expects_reply
            or RECEIPT.fullmatch(_normal(answer.body))
        ):
            continue
        receipt = (
            "verified" if inbox.mailbox else ai_mail._local_delivery(inbox, answer.id)
        )
        if receipt in ("verified", "local", "cached"):
            yield {
                "id": answer.id,
                "body": answer.body,
                "at": answer.created_at,
                "receipt": receipt,
            }


def resolved_ids(store, identity, messages):
    """Local work queue only. Never forge a reply, ACK, or shared cursor."""
    root = store.tmp_dir / "review-decisions"
    if not root.is_dir() or root.is_symlink() or store.tmp_dir.is_symlink():
        return set()
    scope = store._read_json(store.meta_path)["store_id"]
    names = {p.stem for p in root.glob("*.json")}
    resolved = set()
    inbox = None
    for msg in messages:
        if msg.to != [identity] or msg.cc or msg.from_agent == identity:
            continue
        key = _hash([scope, identity, msg.to_dict()])
        if key not in names:
            continue
        events = _events(root / (key + ".json"))
        last = events[-1] if events else {}
        state = last.get("state")
        if state == "ignored" or (state == "handled" and not last.get("reply")):
            resolved.add(msg.id)
        elif state == "covered":
            if inbox is None:
                inbox = (
                    VerifiedInbox(store)
                    if store.mailbox and not isinstance(store, VerifiedInbox)
                    else store
                )
            if any(
                a["id"] == last["reply"] for a in _other_answers(inbox, msg, identity)
            ):
                resolved.add(msg.id)
    return resolved


def _entries(store, *, decisions=False):
    box = getattr(store, "mailbox", None)
    rows = _deliveries(store, box)
    if not rows:
        return
    inbox = (
        VerifiedInbox(store) if box and not isinstance(store, VerifiedInbox) else store
    )
    identities = inbox.local if box else desktop.ENV
    messages = {msg.id: msg for msg in inbox._iter_messages()}
    replies = _build_reply_lookup(list(messages.values()))
    direct = {
        (m.reply_to, m.from_agent, m.thread_id, m.to[0]): m.id
        for m in messages.values()
        if m.reply_to and len(m.to) == 1 and not m.cc
    }
    local_receipts = None
    queued = {}
    if box:
        for identity in identities:
            for m in ai_mail._pending(store, identity):
                if m.reply_to and m.id not in messages:
                    queued[m.reply_to, identity, m.thread_id, m.to[0]] = m.id
    cursors = {identity: inbox._load_merged_cursor(identity) for identity in identities}
    markers = store.tmp_dir / "web-reviewed"
    root = store.tmp_dir / "review-decisions"
    mb.require(
        not any(p.is_symlink() for p in (store.tmp_dir, markers, root)),
        "Unsafe review directory",
    )
    for row in rows:
        identity, mid = row["identity"], row["message_id"]
        msg = messages.get(mid)
        if (
            identity not in cursors
            or not msg
            or msg.thread_id != row["thread"]
            or not mb.ID.fullmatch(mid)
            or msg.from_agent == identity
        ):
            continue
        if box:
            if msg.to != [identity] or msg.cc:
                continue
        elif not desktop.one_peer(msg.to_dict(include_body=False), identity):
            continue
        read, acked, archived = cursors[identity]
        legacy = _hash([dict(row), msg.to_dict()])
        marker = markers / legacy
        old = marker.is_file() and not marker.is_symlink()
        path = root / (_hash([row["store"], identity, msg.to_dict()]) + ".json")
        events = _events(path)
        reason = _reason(row, msg, messages, read)
        if not reason and not (old or events):
            continue
        last = events[-1] if events else {}
        state = last.get("state", "reviewed" if old else "open")
        key = mid, identity, msg.thread_id, msg.from_agent
        reply = direct.get(key)
        # A prior acknowledgement cannot prove delivery of this decision.
        if last.get("resolution"):
            sent = messages.get(last.get("reply"))
            reply = sent.id if (sent and sent.reply_to == mid and sent.from_agent == identity
                                and sent.thread_id == msg.thread_id and sent.to == [msg.from_agent]
                                and not sent.cc) else None
        receipt = ""
        if reply:
            if not box and local_receipts is None:
                local_receipts = _internal_receipts(store, {m.id for m in messages.values() if m.reply_to})
            receipt = "verified" if box else local_receipts.get(reply, "pending")
            # A sent reply and a private assignment are separate receipts.
            # An existing "OK" must not swallow an in-flight follow-up.
            if receipt in ("local", "verified", "cached"):
                if last.get("during_route"):
                    # Sending from an active task appends a mail receipt only.
                    # Restore the last task state, retaining its matched turn.
                    last = next(e for e in reversed(events) if e.get("routed"))
                elif last.get("during_handoff"):
                    last = next(e for e in reversed(events) if e["state"] == "assigned")
                state = last["state"] if last.get("routed") else "handled"
            elif not last.get("routed"):
                state = "pending"
        elif key in queued and (not last.get("resolution") or queued[key] == last.get("reply")):
            state, reply, receipt = "pending", queued[key], "pending"
        elif state == "covered":
            reply = last["reply"]
            match = next(
                (a for a in _other_answers(inbox, msg, identity) if a["id"] == reply),
                None,
            )
            if match:
                receipt = match["receipt"]
            else:
                state = "uncertain"
        elif state in ("pending", "handled", "uncertain") and last.get("reply"):
            state, reply = "uncertain", last["reply"]
        elif mid in acked or mid in archived or replies.is_replied(msg, identity):
            state = "closed"
        # The inbox cursor and a mail receipt do not settle an approved task.
        if (last.get("task") or last.get("routed") or last.get("confirmed")
                or (last.get("resolution") and not last.get("reply"))
                or last.get("state") in ("assigning", "assigned", "awaiting")
                or (last.get("target") and last["state"] in ("open", "failed", "uncertain"))):
            state = last["state"]
        timeout = 1800 if last.get("routed") else 420
        if state in ("sending", "assigning") and time.time() - last["at"] > timeout:
            state = "uncertain"
        remind_at = last.get("remind_at") if state == "snoozed" else None
        if remind_at and remind_at <= time.time():
            state = "due"
        version = _hash([legacy, old, len(events), last, state, reply, receipt])
        item = {
            "store_id": row["store"] if box else "internal",
            "identity": identity,
            "id": mid,
            "thread_id": msg.thread_id,
            "subject": msg.subject,
            "created_at": msg.created_at,
            "reason": reason or "历史审查记录",
            "session": row["session"],
            "version": version,
            "state": state,
            "target": last.get("target"),
            "turn_id": last.get("turn_id"),
            "routed": bool(last.get("routed")),
            "has_result": state == "followed" or (state == "assigned" and bool(_last_feedback(events))),
            "confirmed": bool(last.get("confirmed")),
            "remind_at": remind_at,
            "needs_reply": message_requires_reply(msg, identity),
            "informational": row["state"] == "quiet"
            and not message_requires_reply(msg, identity),
            "reply": reply,
            "receipt": receipt,
            "updated": last.get(
                "at", marker.stat().st_mtime if old else row["updated"]
            ),
        }
        follow = events[-2] if item["confirmed"] and len(events) > 1 else last
        if follow.get("task"):
            item["follow_note"] = follow["note"]
            item["question"] = follow["task"]["question"]
            item["next_check"] = follow["task"]["due"]
        item["from"] = msg.from_agent
        if decisions:
            item["proposal"] = _decision(item, events, messages.get(reply))
        yield item, msg, path, events, row


def lists(store):
    items = [row[0] for row in _entries(store)]
    return (
        sorted(
            (it for it in items if it["state"] not in HISTORY),
            key=lambda it: it["created_at"],
            reverse=True,
        ),
        sorted(
            (it for it in items if it["state"] in HISTORY),
            key=lambda it: it["updated"],
            reverse=True,
        ),
    )


def reviews(store):
    return lists(store)[0]


def _last_feedback(events):
    """Return the most recent handoff only. Reopening starts a fresh decision."""
    for event in reversed(events):
        if event["state"] == "assigned":
            payload = event.get("feedback")
            if payload and event.get("turn_id") and event.get("target"):
                return dict(payload, session=event["target"], turn_id=event["turn_id"])
            return None
        if event["state"] in ("open", "assigning", "awaiting"):
            break
    return None


def _lookup(store, body):
    for entry in _entries(store, decisions=True):
        item = entry[0]
        if (
            item["store_id"] == body.get("store_id")
            and item["identity"] == body.get("receiver")
            and item["id"] == body.get("id")
            and item["version"] == body.get("version")
        ):
            return entry
    raise mb.ValidationError("原信或处理状态已变化，请刷新并核对原记录，勿重复提交。")


def _note(body):
    note = body.get("note")
    mb.require(
        isinstance(note, str) and 0 < len(note.strip()) <= 300 and "\x00" not in note,
        "请填写原因，最多 300 字。",
    )
    return note.strip()


REJECTION = "本人已审核并拒绝本次请求。"


def _decision(item, events, previous):
    if item["state"] not in ("open", "failed", "later", "due") and not item["has_result"]:
        return None
    feedback = _last_feedback(events) if item["state"] == "assigned" else None
    if feedback and feedback.get("proposal") and feedback["proposal"]["action"] != "reply":
        return feedback["proposal"]
    if feedback and not feedback.get("truncated"):
        draft = feedback.get("draft")
        # A standalone Router answer is presented in full for explicit approval.
        # Project reports and private worker notes never become email drafts.
        if (not draft and feedback.get("projects") == [] and feedback.get("summary")
                and not feedback["summary"].startswith("无法核实 Router")):
            draft = feedback["summary"]
        if draft:
            if previous and previous.body.strip() == draft.strip():
                return {"action": "close", "text": "已发送相同回复，同意后办结。"}
            return {"action": "reply", "text": draft}
    if item["reply"]:
        return {"action": "close", "text": "已有回复，同意后办结，不重复发送。"}
    if item["has_result"] or item["informational"]:
        return {"action": "close", "text": "同意后保留结论并办结。"}
    return {"action": "plan", "text": "请根据原信拟定处理方案。能直接回答时，拟好完整回信。"}


def _reply(store, item, msg, path, body, resolution=None):
    from . import publish

    text = body.get("body")
    identity = item["identity"]
    mb.require(
        body.get("confirm") is True
        and body.get("from_agent") == identity
        and body.get("to") == msg.from_agent
        and body.get("reply_to") == msg.id
        and not body.get("cc")
        and isinstance(text, str)
        and 0 < len(text.strip()) <= 32000,
        "请确认发件身份、原发件人、原信和回复正文。",
    )
    with _sync_lock(store.home):
        _lookup(store, body)
        if store.mailbox:
            mb.require(mb.get(store.mailbox["alias"]) == store.mailbox, "邮箱已变更")
        else:
            existing = ai_mail._remote_reply(store, identity, msg.to_dict())
            if existing:
                _record(
                    store,
                    path,
                    "uncertain",
                    reply=existing,
                    note="远端已有直接回复，请同步原邮箱并核对，勿重复发送。",
                )
                return {"state": "uncertain", "reply": existing}
        pending_task = {"during_route": item["routed"]}
        if resolution:
            pending_task = {"resolution": resolution}
        elif item["has_result"] and not item["routed"]:
            pending_task["during_handoff"] = True
        _record(store, path, "sending", **pending_task)
        try:
            args = {
                "from_agent": identity,
                "to": [msg.from_agent],
                "reply_to": msg.id,
                "subject": "",
                "body": text,
                "msg_type": "status",
                "expects_reply": False,
            }
            if store.mailbox:
                from .cooperation import owner_composer
                with owner_composer(store):
                    sent = store._enqueue_locked(**args)
            else:
                sent = store.send_message(**args)
        except Exception as exc:  # noqa: BLE001 - persist uncertainty across adapters
            # Resolve an interrupted write from the signed outbox before any retry.
            state = "failed" if isinstance(exc, mb.ValidationError) else "uncertain"
            _record(store, path, state, **pending_task,
                    note="回复未确认，请核对原线程和待发记录。")
            return {"state": state}
    try:
        if store.mailbox:
            receipt = publish.finish(store, sent)["delivery"]
        else:
            receipt = ai_mail._local_delivery(store, sent["id"])
    except Exception:  # noqa: BLE001 - preserve the original ID even if receipt lookup fails
        receipt = "pending"
    state = "handled" if receipt in ("local", "verified", "cached") else "pending"
    _record(store, path, state, reply=sent["id"], receipt=receipt, **pending_task)
    if not resolution and state == "handled" and (item["routed"] or item["has_result"]):
        state = item["state"]
    return {"state": state, "reply": sent["id"], "receipt": receipt}


def _original_target(store, msg, row, events):
    from .review_sessions import targets

    last = events[-1]
    if last.get("during_handoff"):
        last = next(e for e in reversed(events) if e["state"] == "assigned")
    if last.get("state") != "assigned" or last.get("routed") or not last.get("feedback"):
        return None
    return next((t for t in targets(store, msg, row) if t["agent"] in ("codex", "agy")
                 and t["session"] == last.get("target") and t["token"] == last.get("grant")), None)


def review_action(store, body):
    """All decisions are compare-and-set against the exact original, scope and previous decision."""
    from . import review_router, review_followup as follow
    from .review_sessions import targets

    action = body.get("action")
    mb.require(action in ACTIONS, "Unknown review action")
    item, msg, path, events, row = _lookup(store, body)
    if action == "review-preview":
        options = []
        router = None
        if not item["reply"] and item["state"] not in HISTORY | BLOCKED | {"assigned", "followed"}:
            options = targets(store, msg, row)
        if review_router.available(item):
            router = review_router.option(store, msg, row, events)
        trail = [
            {k: v for k, v in event.items() if k not in ("grant", "feedback", "task")}
            for event in events
        ]
        answers = []
        if not item["reply"] and item["needs_reply"] and item["state"] in (
            "open",
            "failed",
            "later",
            "due",
            "assigned",
        ):
            inbox = VerifiedInbox(store) if store.mailbox else store
            answers = list(_other_answers(inbox, msg, item["identity"]))
        return {
            "answers": answers,
            "proposal": item["proposal"],
            "rejection": REJECTION,
            "body": msg.body,
            "events": trail,
            "feedback": _last_feedback(events),
            "targets": options,
            "router": router,
            "owners": follow.options(store, item, msg, events),
            "follow": follow.detail(events, store, msg),
            "can_rework": (
                item["state"] == follow.DONE
                or (item["has_result"] and bool(_original_target(store, msg, row, events)))
            ),
            "state": item["state"],
        }
    lock = path.with_suffix(".lock")
    mb.require(not lock.is_symlink(), "Unsafe review lock")
    with _file_lock(lock):
        item, msg, path, events, row = _lookup(store, body)
        state = item["state"]
        if "resolution" in body:
            plan = item["proposal"]
            resolution = body["resolution"]
            mb.require(plan and body.get("confirm") is True, "请先核对当前方案。")
            if action == "review-ignore" and resolution == "close":
                mb.require(plan["action"] == "close", "请确认当前办结方案。")
                _record(store, path, "handled", confirmed=True, note="本人同意办结。")
                return {"state": "handled"}
            if action == "review-ignore" and resolution == "ignore":
                _record(store, path, "ignored", resolution=resolution, note="已忽略，保留原信。")
                return {"state": "ignored"}
            mb.require(action == "review-reply" and resolution in ("approve", "reject", "manual"),
                       "请核对本次操作。")
            if resolution == "reject":
                mb.require(body.get("body") == REJECTION, "请核对拒绝回信。")
            elif resolution == "approve":
                mb.require(plan["action"] == "reply" and body.get("body") == plan["text"],
                           "回信方案已变化，请重新核对。")
            return _reply(store, item, msg, path, body, resolution)
        if action == "review-follow":
            return follow.approve(store, item, msg, events, path, body)
        if action == "review-stop-follow":
            mb.require(state == follow.ACTIVE and body.get("confirm") is True, "请核对跟进状态")
            follow._save(store, path, events[-1]["task"], "stop", "已停止后续跟进，原邮件和投递记录保留")
            # Stopping the watch does not accept a pending handoff.
            previous = next((e for e in reversed(events) if not (
                e.get("task") or e.get("during_route") or e.get("during_handoff")
            )), {})
            if previous.get("state") == "assigned" and previous.get("feedback"):
                _record(store, path, "assigned", **{
                    k: v for k, v in previous.items() if k not in ("state", "at")
                })
                return {"state": "assigned"}
            return {"state": follow.STOP}
        if action == "review-reopen":
            mb.require(
                state in ("reviewed", "ignored", "snoozed", "covered")
                or (state == "handled" and not item["reply"]),
                "当前记录不能恢复。",
            )
            _record(store, path, "open", routed=item["routed"])
            return {"state": "open"}
        if action == "review-confirm":
            mb.require(
                state in ("uncertain", "awaiting", "assigned", follow.DONE), "当前无需人工核对。"
            )
            decision = body.get("decision")
            mb.require(decision in ("open", "handled"), "请确认核对结果。")
            note = _note(body)
            if "rework" in body:
                # An old client's "return to pending" must never dispatch a turn.
                mb.require(body["rework"] is True and decision == "open" and item["has_result"]
                           and set(body) <= {"action", "id", "receiver", "identity", "store_id",
                                             "version", "decision", "note", "rework"},
                           "请明确选择打回对象和补充要求。")
                if state == follow.DONE:
                    return follow.reconsider(store, msg, path, item, events[-1], note)
                target = _original_target(store, msg, row, events)
                mb.require(target, "原会话或授权已变更，请重新核对。")
                return _dispatch(store, item, path, target, note)
            mb.require(state != follow.DONE or decision == "handled", "请确认完成或明确打回复核。")
            _record(
                store,
                path,
                decision,
                note=note,
                confirmed=decision == "handled",
                target=item.get("target"),
                turn_id=item.get("turn_id"),
                routed=item["routed"],
            )
            return {"state": decision}
        if action == "review-cover":
            mb.require(
                state in ("open", "failed", "later", "due", "assigned")
                and item["needs_reply"] and not item["reply"]
                and body.get("confirm") is True,
                "请确认这封回复也解决了当前问题。",
            )
            inbox = VerifiedInbox(store) if store.mailbox else store
            match = next(
                (
                    a
                    for a in _other_answers(inbox, msg, item["identity"])
                    if a["id"] == body.get("reply")
                ),
                None,
            )
            mb.require(match, "未找到已核实的同一对话回复。")
            _record(
                store,
                path,
                "covered",
                reply=match["id"],
                note="已核对同一对话中的回复。",
            )
            return {"state": "covered", "reply": match["id"]}
        # Planning is a read-only assignment, including in older Float clients.
        planning = action == "review-assign" and body.get("planning") is True
        if action == "review-route" or planning:
            mb.require(review_router.available(item), "请先核对已有处理记录。")
            if planning:
                mb.require(body.get("work") is False, "重新规划时只能只读。")
                body = {k: v for k, v in body.items() if k != "planning"}
            reg = review_router.validate(store, msg, row, body)
            reg["planning"] = planning
            reg["context"] = review_router.context(events)
            number = _record(
                store, path, "assigning", routed=True, target=reg["session"],
                grant=reg["grant"], instruction=reg["instruction"], work=reg["work"],
                progress="正在重新规划，完成后等你确认。" if planning else "Router 正在处理。",
            )
            worker = Thread(target=review_router.route,
                            args=(store, item, msg, reg, path, number), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                _record(store, path, "failed", target=reg["session"], routed=True,
                        note="无法启动 Router，未通知会话。")
                return {"state": "failed"}
            return {"state": "assigning"}
        mb.require(
            state not in HISTORY | BLOCKED | {follow.DONE}
            and (state != "assigned" or action == "review-reply"),
            "请先核对已有处理记录。",
        )
        mb.require(not item["reply"] or action not in ("review-assign", "review-reply"),
                   "此信已有回复，请单独交给 Router 跟进。")
        if action == "review-done":
            # Older clients only acknowledge the review. It remains recoverable.
            ensure_private_file(
                store.tmp_dir / "web-reviewed" / _hash([dict(row), msg.to_dict()])
            )
            _record(store, path, "reviewed")
            return {"ok": True}
        if action == "review-ignore":
            _record(store, path, "ignored", note=_note(body))
            return {"state": "ignored"}
        if action == "review-later":
            minutes = body.get("minutes")
            mb.require(
                type(minutes) is int and minutes in (5, 15, 60, 240, 1440),
                "请选择提醒时间。",
            )
            remind_at = time.time() + minutes * 60
            _record(store, path, "snoozed", remind_at=remind_at, routed=item["routed"])
            return {"state": "snoozed", "remind_at": remind_at}
        if action == "review-reply":
            return _reply(store, item, msg, path, body)
        option = next(
            (
                o
                for o in targets(store, msg, row)
                if o["token"] == body.get("target")
                and o["session"] == body.get("session")
            ),
            None,
        )
        mb.require(
            option and body.get("confirm") is True,
            "接收会话已变化或没有权限，请重新选择。",
        )
        return _dispatch(store, item, path, option)


def _dispatch(store, item, path, option, rework=""):
    from .review_sessions import transfer

    if rework:
        option = dict(option, rework=rework)
    number = _record(
        store, path, "assigning", target=option["session"], grant=option["token"],
        **({"note": "本人打回复核 · " + rework} if rework else {})
    )
    worker = Thread(
        target=transfer, args=(store, item, option, path, number), daemon=True
    )
    try:
        worker.start()
    except RuntimeError:
        _record(
            store,
            path,
            "failed",
            target=option["session"],
            note="无法启动转交，未通知会话。",
        )
        return {"state": "failed"}
    return {"state": "assigning"}
