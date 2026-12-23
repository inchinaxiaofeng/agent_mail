"""UI surface for the local owner's external mailboxes. Never change the server's default store."""

import json
from pathlib import Path

from . import mailboxes as mb
from .store import ValidationError


def request(server, body, method):
    from .web import AgentMailWebAPI

    internal = server.store
    enabled = internal.home == (Path.home() / ".agent_mail").resolve()
    boxes = [b for b in mb.entries().values() if b["enabled"]] if enabled else []
    if method == "GET":
        data = []
        for b in boxes:
            row = {k: b[k] for k in ("alias", "store_id", "me", "peers", "repository")}
            store = mb.open_box(b)
            row["unread"] = len(store.list_inbox(b["me"], unread_only=True, limit=0))
            row["attention"] = AgentMailWebAPI(store, b["me"]).list_messages(
                agent=b["me"], view="attention", limit=1
            )["total"]
            row["total_messages"] = sum(1 for _ in store._iter_messages())

            data.append(row)
        return {"boxes": data}
    action = body.get("action")
    sid = body.get("store_id")
    if action == "list":
        rows = []
        opts = dict(
            view=body.get("view", "all"),
            q=body.get("q", ""),
            msg_type=body.get("type") or None,
            limit=0,
            unread=bool(body.get("unread")),
        )
        if sid == "all":
            rows.extend(
                dict(m, mailbox="internal", store_id="internal")
                for m in server.api.list_messages(agent="human", **opts)["messages"]
            )
        for box in boxes:
            if sid not in ("all", box["store_id"]):
                continue
            store = mb.open_box(box)
            api = AgentMailWebAPI(store, box["me"])
            queue = store.tmp_dir / "outbox.json"
            pending = json.loads(queue.read_text()) if queue.exists() else {}
            rows.extend(
                dict(mb.tag(box, m), pending=m["id"] in pending)
                for m in api.list_messages(agent=box["me"], **opts)["messages"]
            )
        mb.require(
            sid == "all" or any(sid == b["store_id"] for b in boxes), "Unknown mailbox"
        )
        return {"messages": sorted(rows, key=lambda x: x["created_at"], reverse=True)}
    box = next((b for b in boxes if b["store_id"] == sid), None)
    mb.require(box, "Select one external mailbox")
    store = mb.open_box(box)
    if action == "sync":
        return mb.sync(box, pull_only=body.get("pull_only") is True)
    if action == "thread":
        thread = store.get_thread(
            body["thread_id"], agent_id=box["me"], mark_read=False
        )
        for m in thread["messages"]:
            draft = store.tmp_dir / ("draft-" + m["id"] + ".json")
            if draft.is_file():
                m["suggestion"] = json.loads(draft.read_text())["body"]
        return thread
    if action == "send":
        mb.require(
            body.get("from_agent") == box["me"] and not body.get("cc"),
            "Wrong external identity",
        )
        mb.require(body.get("body", "").strip(), "Empty body")
        kind = body.get("type", "note")
        mb.require(
            kind in ("handoff", "status", "decision", "note", "question"),
            "Invalid mail type",
        )
        return store.send_message(
            box["me"],
            [body["to"]],
            body.get("subject", ""),
            body["body"],
            msg_type=kind,
            reply_to=body.get("reply_to"),
            expects_reply=kind == "handoff" or bool(body.get("expects_reply")),
        )
    if action == "mark":
        mb.require(body["flag"] in ("read", "archive", "ack"), "Unknown flag")
        store.read_message(body["id"])
        return store.mark_messages(
            box["me"],
            [body["id"]],
            read=True,
            ack=body["flag"] == "ack",
            archive=body["flag"] == "archive",
        )
    raise ValidationError("Unknown action")
