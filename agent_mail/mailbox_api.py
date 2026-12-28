"""UI surface for the local owner's external mailboxes. Never change the server's default store."""

import hashlib
import json
import re
from pathlib import Path

from . import mailboxes as mb
from . import team, team_client
from .store import ValidationError


CONTROL_ACTIONS = ("live-settings", "review-preview", "review-done")


def revision(store):
    """Cheap change detector for append-only mail and atomically replaced cursor files."""
    paths = [
        store.home / x
        for x in (
            "messages",
            "cursors",
            "plans",
            "registry",
            "claims",
            "tmp/afk.json",
            "tmp/unread_overrides.json",
        )
    ]
    if store.home == (Path.home() / ".agent_mail").resolve():
        paths.extend((mb.config(), mb.config().parent / "receivers.sqlite3",
                      store.home / "tmp/web-reviewed", store.home / "tmp/desktop/desktop.sqlite3"))
        for box in mb.entries().values():
            if box["enabled"]:
                paths.extend(mb.location(box["store_id"]) / x for x in
                             ("messages", "cursors", "tmp/outbox.json", "tmp/verified.json",
                              "tmp/web-reviewed", "tmp/unread_overrides.json"))
    stamps = []
    for path in paths:
        try:
            stamps.append(path.stat().st_mtime_ns)
        except FileNotFoundError:
            stamps.append(0)
    return hashlib.sha256(str(stamps).encode()).hexdigest()


def _quarantine(box, store, *, token=None, q="", msg_type=None):
    """Read only isolated blobs in this store's last successful local snapshot."""
    from .exchange import Exchange
    from .web import _matches_search

    ex = Exchange(box, store)
    if not mb.team(box) or not ex.anchor.is_file() or ex.cache.is_symlink():
        return
    anchor = json.loads(ex.anchor.read_text(encoding="utf-8"))
    if anchor.get("verified_store") != box["store_id"]:
        return
    for path, sha in anchor.get("unsigned", {}).items():
        if token is not None and sha != token:
            continue
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or path in anchor["files"]:
            continue
        try:
            raw = ex.git("cat-file", "blob", sha, binary=True)
            msg = ex.validate(path, raw)
        except (OSError, ValueError, ValidationError):
            # A missing local object must not hide other archived mail.
            continue
        if msg.refs or (msg_type and msg.type != msg_type):
            continue
        if q and not _matches_search(msg, q.strip().lower()):
            continue
        # Never expose a claim as a trusted message ID, parent, or thread.
        if token is not None:
            yield {"body": msg.body}
        else:
            yield mb.tag(box, {"token": sha, "subject": msg.subject,
                               "claimed_from": msg.from_agent, "to": msg.to,
                               "created_at": msg.created_at, "type": msg.type})


def request(server, body, method):
    from .web import AgentMailWebAPI, _build_reply_lookup, _mail_counts
    from .web_reviews import review_action, reviews

    internal = server.store
    enabled = internal.home == (Path.home() / ".agent_mail").resolve()
    boxes = [b for b in mb.entries().values() if b["enabled"]] if enabled else []
    if method == "GET":
        auto_read_replied = bool((body or {}).get("auto_read_replied"))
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
            counts = {
                identity: _mail_counts(
                    store, identity, messages, replies, auto_read_replied=auto_read_replied
                )
                for identity in ids
            }
            row.update(counts[b["me"]])
            if mb.team(b):
                from .team_delivery import VerifiedInbox, live_receivers, presence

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
                if not b.get("observe") and b["me"].startswith("human@"):
                    snapshot = VerifiedInbox(store)
                    row.update(live_receivers=live_receivers(snapshot), reviews=reviews(snapshot))
            data.append(row)
        return {"boxes": data, "can_mount": enabled,
                "internal_reviews": reviews(internal) if enabled else []}
    action = body.get("action")
    sid = body.get("store_id")
    if action in ("review-preview", "review-done") and sid == "internal":
        mb.require(enabled and body.get("identity") == "human", "请选择本机 human 身份")
        return review_action(internal, body)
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
    if action == "chat-contacts":
        from .chat import list_chat_contacts

        auto_read = body.get("auto_read_replied", True)
        mode = str(body.get("mode") or "direct").strip().lower()
        contacts = []
        if sid == "all":
            int_peers = [p["agent_id"] for p in internal.list_peers() if p.get("agent_id")]
            for c in list_chat_contacts(
                internal,
                "human",
                roster_peers=int_peers,
                auto_read_replied=bool(auto_read),
                mode=mode,
            ):
                contacts.append(dict(c, store_id="internal", mailbox="internal"))
        for box in boxes:
            if sid not in ("all", box["store_id"]):
                continue
            store = mb.open_box(box)
            me = box["me"] if sid == "all" else body.get("identity", box["me"])
            mb.require(me in mb.senders(box), "Wrong identity")
            roster = team.directory(list(store._iter_messages())) if mb.team(box) else None
            peers = team.targets(box, store, roster) if roster else box["peers"]
            for c in list_chat_contacts(
                store,
                me,
                my_identities=mb.senders(box),
                roster_peers=peers,
                auto_read_replied=bool(auto_read),
                mode=mode,
            ):
                contacts.append(mb.tag(box, c))
        mb.require(
            sid == "all" or any(sid == b["store_id"] for b in boxes), "Unknown mailbox"
        )
        contacts.sort(
            key=lambda c: (
                1 if c.get("pinned") else 0,
                1 if c.get("message_count", 0) > 0 else 0,
                1 if c.get("last_message_at") else 0,
                c.get("last_message_at", ""),
                c.get("last_message_id", ""),
            ),
            reverse=True,
        )
        return {"contacts": contacts, "mode": mode}
    if action == "chat-messages":
        from .chat import get_chat_timeline

        box = next((b for b in boxes if b["store_id"] == sid), None)
        mb.require(box, "Unknown mailbox")
        store = mb.open_box(box)
        me = body.get("identity", box["me"])
        mb.require(me in mb.senders(box), "Wrong identity")
        roster = team.directory(list(store._iter_messages())) if mb.team(box) else None
        peers = team.targets(box, store, roster) if roster else box["peers"]
        req_limit = int(body.get("limit", 40) or 40)
        mb.require(req_limit >= 0, "Invalid limit")
        data = get_chat_timeline(
            store,
            me,
            str(body.get("person") or ""),
            my_identities=mb.senders(box),
            roster_peers=peers,
            limit=req_limit,
            before_id=body.get("before_id") or None,
            mark_read=bool(body.get("mark_read")),
            auto_read_replied=bool(body.get("auto_read_replied", True)),
            scope=str(body.get("scope") or "me"),
        )
        data["store_id"] = box["store_id"]
        data["mailbox"] = box["alias"]
        data["messages"] = [mb.tag(box, m) for m in data["messages"]]
        return data
    if action == "list":
        rows, quarantine = [], []
        try:
            req_limit = int(body["limit"]) if body.get("limit") is not None else 0
            req_offset = int(body.get("offset") or 0)
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid limit or offset") from exc
        if req_limit < 0 or req_offset < 0:
            raise ValidationError("limit and offset must be >= 0")
        group_threads = bool(body.get("group_threads"))
        opts = {
            "view": body.get("view", "all"),
            "q": body.get("q", ""),
            "msg_type": body.get("type") or None,
            "unread": bool(body.get("unread")),
            "group_threads": group_threads,
            "auto_read_replied": bool(body.get("auto_read_replied")),
        }
        if sid == "all":
            res_int = server.api.list_messages(agent="human", limit=0, offset=0, **opts)
            rows.extend(
                dict(m, mailbox="internal", store_id="internal")
                for m in res_int["messages"]
            )
            for box in boxes:
                store = mb.open_box(box)
                me = box["me"]
                mb.require(me in mb.senders(box), "Wrong identity")
                api = AgentMailWebAPI(store, me)
                queue = store.tmp_dir / "outbox.json"
                pending = json.loads(queue.read_text(encoding="utf-8")) if queue.exists() else {}
                res_box = api.list_messages(agent=me, limit=0, offset=0, **opts)
                rows.extend(
                    dict(mb.tag(box, m), pending=bool(m.get("pending") or m["id"] in pending))
                    for m in res_box["messages"]
                )
                if opts["view"] == "archived" and not opts["unread"] and mb.team(box):
                    quarantine.extend(_quarantine(box, store, q=opts["q"], msg_type=opts["msg_type"]))
            rows.sort(key=lambda x: (x.get("created_at", ""), x.get("id", "")), reverse=True)
            total = len(rows)
            sliced = rows[req_offset : req_offset + req_limit] if req_limit > 0 else rows[req_offset:]
            has_more = bool(req_limit > 0 and (req_offset + len(sliced)) < total)
            result = {
                "messages": sliced,
                "total": total,
                "offset": req_offset,
                "limit": req_limit,
                "has_more": has_more,
                "group_threads": group_threads,
            }
            if quarantine:
                result["quarantined"] = sorted(quarantine, key=lambda x: x["created_at"], reverse=True)
            return result

        box = next((b for b in boxes if b["store_id"] == sid), None)
        mb.require(box, "Unknown mailbox")
        store = mb.open_box(box)
        me = body.get("identity", box["me"])
        mb.require(me in mb.senders(box), "Wrong identity")
        api = AgentMailWebAPI(store, me)
        queue = store.tmp_dir / "outbox.json"
        pending = json.loads(queue.read_text(encoding="utf-8")) if queue.exists() else {}
        res_box = api.list_messages(agent=me, limit=req_limit, offset=req_offset, **opts)
        rows = [
            dict(mb.tag(box, m), pending=bool(m.get("pending") or m["id"] in pending))
            for m in res_box["messages"]
        ]
        if opts["view"] == "archived" and not opts["unread"] and mb.team(box):
            quarantine.extend(_quarantine(box, store, q=opts["q"], msg_type=opts["msg_type"]))
        result = {
            "messages": rows,
            "total": res_box.get("total", len(rows)),
            "offset": res_box.get("offset", req_offset),
            "limit": res_box.get("limit", req_limit),
            "has_more": bool(res_box.get("has_more", False)),
            "group_threads": group_threads,
        }
        if "parsed_query" in res_box:
            result["parsed_query"] = res_box["parsed_query"]
        if quarantine:
            result["quarantined"] = sorted(quarantine, key=lambda x: x["created_at"], reverse=True)
        return result
    box = next((b for b in boxes if b["store_id"] == sid), None)
    mb.require(box, "Select one external mailbox")
    store = mb.open_box(box)
    me = body.get("identity", box["me"])
    mb.require(me in mb.senders(box), "Wrong identity")
    if action in CONTROL_ACTIONS:
        mb.require(
            mb.team(box) and body.get("identity") == box["me"] and me.startswith("human@")
            and not box.get("observe"),
            "请选择本机邮箱所有者",
        )
        if action == "live-settings":
            from .team_delivery import update_live_receiver

            return update_live_receiver(store, body)
        return review_action(store, body)
    if action == "quarantine":
        token = body.get("token")
        mb.require(isinstance(token, str) and token, "Missing archive entry")
        item = next(_quarantine(box, store, token=token), None)
        mb.require(item, "隔离记录已变更，请刷新归档")
        return item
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
        thread = store.get_thread(
            body["thread_id"],
            agent_id=me,
            mark_read=bool(body.get("mark_read")),
            auto_read_replied=bool(body.get("auto_read_replied")),
        )
        for m in thread["messages"]:
            draft = store.tmp_dir / ("draft-" + m["id"] + ".json")
            if draft.is_file():
                m["suggestion"] = json.loads(draft.read_text(encoding="utf-8"))["body"]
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
        sent = store.send_message(
            me,
            [body["to"]],
            body.get("subject", ""),
            body["body"],
            msg_type=kind,
            reply_to=body.get("reply_to"),
            expects_reply=kind == "handoff" or bool(body.get("expects_reply")),
        )
        if body.get("reply_to") and body.get("mark_read_reply_to", True):
            try:
                store.mark_messages(me, [body["reply_to"]], read=True, ack=False)
            except Exception:
                pass
        return sent
    if action == "mark":
        flag = body.get("flag")
        mb.require(flag in ("read", "unread", "archive", "ack"), "Unknown flag")
        raw_ids = body.get("ids")
        if isinstance(raw_ids, list) and raw_ids:
            msg_ids = [str(x) for x in raw_ids if isinstance(x, str) and x.strip()]
            mb.require(msg_ids, "Missing message ids")
            for mid in msg_ids:
                store.read_message(mid)
        else:
            msg_ids = [body["id"]]
            store.read_message(body["id"])
        return store.mark_messages(
            me,
            msg_ids,
            read=(flag != "unread"),
            ack=(flag == "ack"),
            archive=(flag == "archive"),
        )
    raise ValidationError("Unknown action")
