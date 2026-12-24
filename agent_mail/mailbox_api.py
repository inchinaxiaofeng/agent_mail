"""UI surface for the local owner's external mailboxes. Never change the server's default store."""

import hashlib
import json
from pathlib import Path

from . import mailboxes as mb
from . import team, team_client
from .store import ValidationError


def revision(store):
    """Cheap change detector for append-only mail and atomically replaced cursor files."""
    paths = [store.home / x for x in ("messages", "cursors", "plans", "registry", "claims", "tmp/afk.json")]
    if store.home == (Path.home() / ".agent_mail").resolve():
        paths.append(mb.config())
        for box in mb.entries().values():
            if box["enabled"]:
                paths.extend(mb.location(box["store_id"]) / x for x in
                             ("messages", "cursors", "tmp/outbox.json", "tmp/verified.json"))
    stamps = []
    for path in paths:
        try:
            stamps.append(path.stat().st_mtime_ns)
        except FileNotFoundError:
            stamps.append(0)
    return hashlib.sha256(str(stamps).encode()).hexdigest()


def request(server, body, method):
    from .web import AgentMailWebAPI, _build_reply_lookup, _mail_counts

    internal = server.store
    enabled = internal.home == (Path.home() / ".agent_mail").resolve()
    boxes = [b for b in mb.entries().values() if b["enabled"]] if enabled else []
    if method == "GET":
        data = []
        for b in boxes:
            row = {k: b[k] for k in ("alias", "store_id", "me", "peers", "repository")}
            store = mb.open_box(b)
            ids = mb.senders(b)
            messages = list(store._iter_messages())
            replies = _build_reply_lookup(messages)
            roster = team.directory(messages) if mb.team(b) else None
            contacts = team.targets(b, store, roster) if roster else b["peers"]
            row["peers"] = [a for a in contacts if a != b["me"]]
            counts = {identity: _mail_counts(store, identity, messages, replies) for identity in ids}
            row.update(counts[b["me"]])
            if mb.team(b):
                from .team_delivery import presence

                status = presence(b)
                row.update(team.view(b, store, roster))
                for member in row["members"]:
                    for agent in member["agents"]:
                        agent["status"] = status.get(agent["address"], "unknown")
                row.update(
                    identities=ids,
                    counts_by_identity=counts,
                    observe=b.get("observe", False),
                    autosync=b.get("autosync", False),
                    identity_peers={i: [a for a in contacts if a != i] for i in ids},
                )
            data.append(row)
        return {"boxes": data, "can_mount": enabled}
    action = body.get("action")
    sid = body.get("store_id")
    if action == "discover":
        mb.require(enabled, "Only available in the default owner workspace")
        return team_client.discover(body.get("repository"))
    if action == "mount":
        mb.require(
            enabled
            and all(
                isinstance(body.get(k), str) and body[k]
                for k in ("alias", "repository", "store_id", "username")
            )
            and type(body.get("observe", False)) is bool
            and str(body.get("repository_id", "")).isdigit(),
            "Incomplete team configuration",
        )
        return team_client.mount(
            body["alias"],
            body["repository"],
            str(body["repository_id"]),
            body["username"],
            body["store_id"],
            observe=body.get("observe", False),
        )
    if action == "list":
        rows = []
        opts = {
            "view": body.get("view", "all"),
            "q": body.get("q", ""),
            "msg_type": body.get("type") or None,
            "limit": 0,
            "unread": bool(body.get("unread")),
        }
        if sid == "all":
            rows.extend(
                dict(m, mailbox="internal", store_id="internal")
                for m in server.api.list_messages(agent="human", **opts)["messages"]
            )
        for box in boxes:
            if sid not in ("all", box["store_id"]):
                continue
            store = mb.open_box(box)
            me = box["me"] if sid == "all" else body.get("identity", box["me"])
            mb.require(me in mb.senders(box), "Wrong identity")
            api = AgentMailWebAPI(store, me)
            queue = store.tmp_dir / "outbox.json"
            pending = json.loads(queue.read_text()) if queue.exists() else {}
            rows.extend(
                dict(mb.tag(box, m), pending=m["id"] in pending)
                for m in api.list_messages(agent=me, **opts)["messages"]
            )
        mb.require(
            sid == "all" or any(sid == b["store_id"] for b in boxes), "Unknown mailbox"
        )
        return {"messages": sorted(rows, key=lambda x: x["created_at"], reverse=True)}
    box = next((b for b in boxes if b["store_id"] == sid), None)
    mb.require(box, "Select one external mailbox")
    store = mb.open_box(box)
    me = body.get("identity", box["me"])
    mb.require(me in mb.senders(box), "Wrong identity")
    if action == "autosync":
        mb.require(
            mb.team(box) and me == box["me"] and type(body.get("enabled")) is bool,
            "Select the workspace owner",
        )
        updated = mb.update(box["alias"], autosync=body["enabled"])
        return {"autosync": updated["autosync"]}
    if action in ("register-agent", "group"):
        mb.require(
            mb.team(box)
            and me == box["me"]
            and me.startswith("human@")
            and not box.get("observe"),
            "Select the workspace owner",
        )
        if action == "register-agent":
            return team_client.register(
                box,
                body["name"],
                body["adapter"],
                body.get("capabilities", []),
                body.get("enabled", True),
            )
        return team.announce(box, team.group(body["name"], body["members"]))
    if action == "sync":
        return mb.sync(box, pull_only=body.get("pull_only") is True)
    if action == "thread":
        thread = store.get_thread(body["thread_id"], agent_id=me, mark_read=False)
        for m in thread["messages"]:
            draft = store.tmp_dir / ("draft-" + m["id"] + ".json")
            if draft.is_file():
                m["suggestion"] = json.loads(draft.read_text())["body"]
        return thread
    if action == "send":
        mb.require(
            body.get("from_agent") == me and not body.get("cc"),
            "Wrong external identity",
        )
        mb.require(body.get("body", "").strip(), "Empty body")
        kind = body.get("type", "note")
        mb.require(
            kind in ("handoff", "status", "decision", "note", "question"),
            "Invalid mail type",
        )
        return store.send_message(
            me,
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
            me,
            [body["id"]],
            read=True,
            ack=body["flag"] == "ack",
            archive=body["flag"] == "archive",
        )
    raise ValidationError("Unknown action")
