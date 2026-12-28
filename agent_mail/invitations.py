"""Voluntary, single-peer coordination. The original mail thread is the only log."""

from __future__ import annotations

import json
import re
import time
from contextlib import nullcontext
from datetime import datetime, timezone

from . import mailboxes as mb
from .models import parse_duration_seconds, parse_iso
from .store import ValidationError
from .sync import _file_lock
from .team import address

PREFIX = "[amail-invite:v1] "
TITLES = {
    "open": "邀请",
    "accept": "接受",
    "defer": "稍后",
    "decline": "拒绝",
    "narrow": "缩小范围",
    "leave": "退出",
    "cancel": "取消",
    "finish": "完成",
}
AVAILABLE = {
    "open": ("accept", "defer", "decline"),
    "defer": ("accept", "decline"),
    "accept": ("narrow", "leave", "finish"),
    "narrow": ("narrow", "leave", "finish"),
}
LOCAL = ("human", "codex", "agy", "cc")


def _scope(value):
    mb.require(isinstance(value, str) and 0 < len(value) <= 256, "请用逗号分隔范围")
    parts = value.split(",")
    mb.require(
        len(parts) <= 12
        and len(set(parts)) == len(parts)
        and all(re.fullmatch(r"[\w.-]{1,40}", p) for p in parts),
        "请使用不重复的短范围名",
    )
    return sorted(parts)


def _valid(msg):
    return (
        msg.type == "status"
        and msg.priority == "normal"
        and not msg.expects_reply
        and not msg.cc
        and not msg.target_session
        and len(msg.to) == 1
        and msg.to[0] != msg.from_agent
        and msg.subject.startswith(PREFIX)
    )


def _event(msg):
    if not _valid(msg) or len(msg.body) > 2048:
        return None
    try:
        event = json.loads(msg.body.strip().split("\n")[-1])
        if not isinstance(event, dict) or set(event) != {"action", "scope", "base", "until"}:
            return None
        until = event["until"]
        if type(until) is not int or not 0 <= until < 2**32 or event["action"] not in TITLES:
            return None
        event["scope"] = _scope(event["scope"])
        return event
    except (TypeError, ValueError, RecursionError, ValidationError):
        return None


def _choices(state, agent):
    actions = AVAILABLE.get(state["state"], ())
    if not actions:
        return ()
    return ("cancel",) if agent == state["from"] else actions


def _allowed(state, action, scope, until):
    current = state["scope"]
    if state["until"] and not (0 < until <= state["until"]):
        return False
    if action == "narrow":
        return set(scope) < set(current)
    if action == "accept":
        return set(scope) <= set(current)
    return current == scope and until == state["until"]


def project(root, replies, agent, now):
    """Follow only the recipient's chain. Sender cancellation ends outstanding work."""
    first = _event(root)
    mb.require(
        first
        and first["action"] == "open"
        and first["base"] == ""
        and root.thread_id == root.id
        and not root.reply_to
        and agent in (root.from_agent, root.to[0]),
        "未找到本身份的有效邀请",
    )
    sender, peer = root.from_agent, root.to[0]
    state = {
        "id": root.id,
        "from": sender,
        "to": peer,
        "subject": root.subject[len(PREFIX) :],
        "head": root.id,
        "state": "open",
        "scope": first["scope"],
        "until": first["until"],
    }
    children = {}
    cancelled = False
    for msg in replies:
        if msg.reply_to != root.id or msg.thread_id != root.id or msg.subject != root.subject:
            continue
        event = _event(msg)
        if not event or not isinstance(event["base"], str):
            continue
        if msg.from_agent == sender and msg.to == [peer] and event["action"] == "cancel":
            cancelled = True
        elif msg.from_agent == peer and msg.to == [sender]:
            children.setdefault(event["base"], []).append((msg, event))
    while state["state"] in AVAILABLE:
        options = children.pop(state["head"], [])
        # A competing response from a second device cannot undo an explicit exit.
        for msg, event in sorted(
            options, key=lambda x: (x[1]["action"] not in ("decline", "leave", "finish"), x[0].id)
        ):
            act, scope, until = event["action"], event["scope"], event["until"]
            if act not in _choices(state, peer) or not _allowed(state, act, scope, until):
                continue
            try:
                sent = parse_iso(msg.created_at).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
            if state["until"] and sent >= state["until"]:
                continue
            state.update(head=msg.id, state=act, scope=scope, until=until)
            break
        else:
            break
    if state["state"] in AVAILABLE:
        if cancelled:
            state["state"] = "cancel"
        elif state["until"] and now >= state["until"]:
            state["state"] = "expired"
    state["actions"] = list(_choices(state, agent))
    state["claim"] = state["scope"] if state["state"] in ("accept", "narrow") else []
    return state


def _records(store, agent):
    if store.mailbox:
        from . import ai_mail
        from .team_delivery import VerifiedInbox, active_addresses

        mb.require(
            mb.team(store.mailbox) and agent in mb.senders(store.mailbox), "请选择本机团队身份"
        )
        view = VerifiedInbox(store, agent)
        peers = active_addresses(view)
        pending = list(ai_mail._pending(store, agent))
    else:
        store.require_internal_home()
        mb.require(agent in LOCAL, "请选择本机身份")
        view, peers, pending = store, LOCAL, []
    roots, children = {}, {}
    for msg in view._iter_messages():
        if not _valid(msg) or agent not in (msg.from_agent, msg.to[0]):
            continue
        if store.mailbox:
            if not address(msg.from_agent) or not address(msg.to[0]):
                continue
        elif msg.from_agent not in LOCAL or msg.to[0] not in LOCAL:
            continue
        if msg.reply_to:
            children.setdefault(msg.reply_to, []).append(msg)
        elif msg.thread_id == msg.id:
            roots[msg.id] = msg
    return roots, children, peers, pending


def _process(store, agent, args):
    from . import ai_mail, desktop

    roots, children, peers, pending = _records(store, agent)
    now = time.time()
    action = args.action

    def read(mid):
        mb.require(desktop.ID.fullmatch(mid) and mid in roots, "请核对本邮箱的完整邀请 ID")
        return project(roots[mid], children.get(mid, []), agent, now)

    if action == "list":
        items = []
        for mid in sorted(roots, reverse=True):
            try:
                state = read(mid)
            except (ValidationError, ValueError):
                continue
            if state["actions"] or args.history:
                items.append(state)
            if len(items) == 20:
                break
        return {"items": items}
    if action == "status":
        return read(args.mid)
    ttl = getattr(args, "ttl", None)
    duration = parse_duration_seconds(ttl) if ttl is not None else 0
    mb.require(duration <= 365 * 86400, "最长一年")
    until = int(now + duration + 1) if duration else 0
    if action == "open":
        peer = args.to
        subject = PREFIX + args.subject.strip()
        mb.require(
            peer != agent and peer in peers and (not store.mailbox or address(peer)),
            "只能邀请一位其他有效成员",
        )
        mb.require(
            0 < len(subject) - len(PREFIX) <= 160 and subject.isprintable(), "请填写简短的单行主题"
        )
        scope = _scope(args.scope)
        base = ""
        parent = None
        for mid, original in roots.items():
            if (
                original.from_agent == agent
                and original.to == [peer]
                and original.subject == subject
            ):
                prior = read(mid)
                mb.require(not prior["actions"], "相同邀请仍有效，请查 " + mid)
        mb.require(
            not any(m.subject == subject and m.to == [peer] for m in pending),
            "邀请待同步，勿重复发送",
        )
    else:
        state = read(args.mid)
        mb.require(getattr(args, "head", state["head"]) == state["head"], "邀请已变化，请刷新")
        mb.require(action in state["actions"], "身份、步骤或有效期不匹配，请先查看邀请")
        peer = state["to"] if agent == state["from"] else state["from"]
        subject = roots[args.mid].subject
        parent, base = args.mid, state["head"]
        scope = _scope(args.scope) if getattr(args, "scope", None) is not None else state["scope"]
        until = until or state["until"]
        mb.require(_allowed(state, action, scope, until), "只能缩小范围或缩短期限")
        mb.require(not any(m.reply_to == parent for m in pending), "已有待同步的操作，勿重发")
    event = {"action": action, "base": base, "scope": ",".join(scope), "until": until}
    expiry = datetime.fromtimestamp(until, timezone.utc).isoformat() if until else "不限时"
    body = f"{TITLES[action]} · {event['scope']} · {expiry}\n" + json.dumps(
        event, ensure_ascii=False, separators=(",", ":")
    )
    preview = {
        "action": action,
        "to": peer,
        "subject": subject,
        "reply_to": parent,
        "scope": scope,
        "until": until,
    }
    if not args.confirm:
        return {**preview, "preview": True}
    msg = store.send_message(agent, [peer], subject, body, msg_type="status", reply_to=parent)
    return {**ai_mail.receipt(store, msg), "action": action, "invitation": parent or msg["id"]}


def dispatch(store, args):
    from . import ai_mail

    agent = ai_mail.identity(args.actor)
    writing = getattr(args, "confirm", False)
    if writing:
        mb.require(
            not store.tmp_dir.is_symlink() and not (store.tmp_dir / "invites.lock").is_symlink(),
            "请核对本机临时目录",
        )
    with _file_lock(store.tmp_dir / "invites.lock") if writing else nullcontext():
        return _process(store, agent, args)


def register(sub, common):
    parser = sub.add_parser("invite", help="单人邀请与临时认领，默认预览")
    ops = parser.add_subparsers(dest="action", required=True)
    for op in ("list", "status", *TITLES):
        cmd = ops.add_parser(op, parents=[common], allow_abbrev=False)
        cmd.add_argument("--as", dest="actor", required=True)
        if op == "list":
            cmd.add_argument("--history", action="store_true")
        elif op == "open":
            cmd.add_argument("--to", required=True)
            cmd.add_argument("--subject", required=True)
        else:
            cmd.add_argument("mid")
        if op in ("open", "accept", "narrow"):
            cmd.add_argument("--scope", required=op != "accept")
            cmd.add_argument("--ttl")
        if op in TITLES:
            cmd.add_argument("--confirm", action="store_true")


def web_local(internal, body):
    """Only the local person can act. An external mailbox must match both store and identity."""
    from argparse import Namespace

    allowed = {"op", "store_id", "identity"}
    action = body.get("op")
    mb.require(isinstance(action, str) and action in ("list", *TITLES), "请核对邀请操作")
    boxes = [
        b
        for b in mb.entries().values()
        if b["enabled"]
        and mb.team(b)
        and b["me"].startswith("human@")
        and not b.get("observe")
        and not b.get("mounting")
    ]
    sid = body.get("store_id")
    box = next((b for b in boxes if b["store_id"] == sid), None)
    mb.require(sid == "internal" or box, "请核对邮箱")
    actor = box["me"] if box else "human"
    mb.require(body.get("identity") == actor, "仅可使用本人身份")
    store = mb.open_box(box) if box else internal
    args = Namespace(action=action, actor=actor, history=False)
    if action != "list":
        allowed.add("confirm")
        mb.require(type(body.get("confirm")) is bool, "请核对是否发送")
        args.confirm = body["confirm"]
        fields = ["subject", "to", "scope"] if action == "open" else ["mid", "head"]
        if action == "narrow":
            fields.append("scope")
        if action in ("open", "accept", "narrow") and "ttl" in body:
            fields.append("ttl")
        for key in fields:
            mb.require(isinstance(body.get(key), str) and body[key], "请核对邀请字段")
            setattr(args, key, body[key])
            allowed.add(key)
    mb.require(set(body) == allowed, "不支持此邀请字段")
    result = dispatch(store, args)
    if action == "list":
        result["boxes"] = [{"name": "内部", "store_id": "internal", "identity": "human"}] + [
            {"name": b["alias"], "store_id": b["store_id"], "identity": b["me"]} for b in boxes
        ]
    return result
