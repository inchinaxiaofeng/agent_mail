"""Inspect or stop a Desktop wait. Never reserve or launch a turn."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing

from . import ai_mail, desktop, team_desktop
from . import mailboxes as mb
from .models import parse_duration_seconds
from .store import ValidationError
from .team_delivery import VerifiedInbox, _scope, active_addresses

# Only a completed Desktop delivery counts as notified. A reserved reply ID alone
# means neither a transport receipt nor permission to attempt another wake.
STATES = {
    "busy": "queued",
    "waiting": "queued",
    "reserved": "dispatching",
    "review": "review",
    "handled": "handled",
    "delivered": "notified",
    "completed": "notified",
}


def _matches(msg, mid, tid, sender, receiver):
    return (
        msg.id == mid
        and msg.thread_id == tid
        and msg.from_agent == sender
        and msg.to == [receiver]
        and not msg.cc
    )


def _status(store, agent, mid, cancel, timeout):
    box = store.mailbox
    if box:
        desktop_agent, cfg = team_desktop._config(box, agent)
        mb.require(
            mb.team(box) and cfg,
            "该邮箱未启用当前身份的 Desktop 回信路由",
        )
        scope = _scope(box, agent)
        path = mb.config().parent / "receivers.sqlite3"
        registry = team_desktop.registry(desktop_agent)
    else:
        mb.require(agent in desktop.ENV, "请选择内部 Desktop 身份")
        registry = desktop.Desktop(store, agent, readonly=True)
        scope, path = registry.scope, registry.path

    sid = desktop.current_session(registry.agent)
    mb.require(
        sid and desktop.SESSION.fullmatch(sid) and path.is_file() and not path.is_symlink(),
        "请在已登记的发问会话中核对",
    )
    owner = registry.sessions().get(sid, {})
    mb.require(
        owner.get("origin") == "desktop" and owner.get("role") == "worker",
        "当前 Desktop 会话未登记或已停用",
    )
    editing = cancel or timeout is not None
    if editing:
        mb.require(
            desktop.verified_session(registry.agent, owner["workspace"]) == sid,
            "请在原 Desktop 会话操作",
        )
    uri = path.absolute().as_uri() + ("?mode=rw" if editing else "?mode=ro")
    from .platform_compat import connect_sqlite
    with closing(connect_sqlite(uri, timeout=2, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if editing else "BEGIN")
        q = db.execute(
            "SELECT * FROM questions WHERE store=? AND agent=? AND mid=? AND sid=?",
            (*scope, mid, sid),
        ).fetchone()
        mb.require(q, "当前会话未登记这个问题。请核对原发信 ID，勿重发。")
        tid, peer, answer = q["tid"], q["peer"], q["answer"]
        if box:
            job = db.execute(
                """SELECT state,reason FROM deliveries WHERE store=? AND identity=?
                              AND message_id=? AND thread=? AND session=?""",
                (*scope, answer, tid, sid),
            ).fetchone()
        else:
            binding = registry._binding(db, tid)
            mb.require(
                binding
                and binding["sid"] == sid
                and binding["source"] != "unbound"
                and binding["peer"] == peer,
                "原会话绑定已变化，请核对原线程。",
            )
            job = db.execute(
                """SELECT state,reason FROM deliveries WHERE store=? AND agent=?
                              AND mid=? AND tid=? AND sid=? AND peer=?""",
                (*scope, answer, tid, sid, peer),
            ).fetchone()
        limit = desktop.wait_limit(db, scope, mid)
        ended = desktop.stopped(db, scope, mid)
        if editing:
            mb.require(
                not answer
                or (
                    job
                    and job["reason"] in ("answer", "cooperation")
                    and (
                        job["state"] in ("busy", "waiting") or (ended and job["state"] == "handled")
                    )
                ),
                "回投已开始或结果待核，不能撤回",
            )
            mb.require(not ended or cancel, "等待已经结束")
            if not ended:
                deadline = None
                if not cancel:
                    secs = parse_duration_seconds(timeout)
                    mb.require(secs <= 365 * 86400, "请使用一年内的等待时长")
                    deadline = time.time() + secs
                db.execute(
                    "CREATE TABLE IF NOT EXISTS wait_limits(store TEXT,agent TEXT,mid TEXT,"
                    "cancelled INTEGER,deadline REAL,PRIMARY KEY(store,agent,mid))"
                )
                db.execute(
                    "INSERT OR REPLACE INTO wait_limits VALUES(?,?,?,?,?)",
                    (*scope, mid, int(cancel), deadline),
                )
                if cancel and answer:
                    table_key = "identity=? AND message_id=?" if box else "agent=? AND mid=?"
                    db.execute(
                        "UPDATE deliveries SET state='handled',updated=? WHERE store=? AND "
                        + table_key
                        + " AND state IN ('busy','waiting')",
                        (time.time(), *scope, answer),
                    )
                ended = desktop.stopped(db, scope, mid)
                limit = desktop.wait_limit(db, scope, mid)
        # A completed or in-flight dispatch must never be relabelled as expired.
        if ended and (not answer or job and job["state"] in ("busy", "waiting", "handled")):
            return {"id": mid, "state": ended}
        extra = {"deadline": limit["deadline"]} if limit and limit["deadline"] else {}
        if editing:
            return {"id": mid, "state": "queued" if answer else "waiting", **extra}
    view = VerifiedInbox(store, agent) if box else store
    if box and mid not in view.messages:
        if not answer and any(
            _matches(m, mid, tid, agent, peer) for m in ai_mail._pending(store, agent)
        ):
            return {"id": mid, "state": "sync-pending", **extra}
        raise ValidationError("未找到已验证的原问题，核对同步记录，勿重发。")
    if box:
        mb.require(peer in active_addresses(view), "对端身份已停用，请核对原线程。")
    if not box:
        for identifier in (mid, answer):
            if identifier:
                mb.require(desktop.ID.fullmatch(identifier), "无效的消息 ID")
                matches = list(store.messages_dir.glob(identifier + "_*.md"))
                mb.require(
                    len(matches) == 1 and not matches[0].is_symlink(),
                    "原信副本不唯一，请核对。",
                )
    original, _ = view._resolve_message(mid)
    mb.require(_matches(original, mid, tid, agent, peer), "原问题身份或线程不匹配")
    if not answer:
        return {"id": mid, "state": "waiting", **extra}
    mb.require(desktop.ID.fullmatch(answer), "无效回信记录")
    response, _ = view._resolve_message(answer)
    mb.require(
        _matches(response, answer, tid, peer, agent) and response.reply_to == mid,
        "回信不匹配，请核对原线程。",
    )
    state = STATES.get(job["state"], "review") if job and job["reason"] in ("answer", "cooperation") else "review"
    return {"id": mid, "state": state, "answer": answer, **extra}


def status(store, agent, mid, *, cancel=False, timeout=None):
    mb.require(desktop.ID.fullmatch(mid), "请使用完整的原问题 ID")
    try:
        return _status(store, agent, mid, cancel, timeout)
    except (sqlite3.Error, OSError) as exc:
        raise ValidationError("本机投递记录暂不可用，请核对原线程，勿重发。") from exc
