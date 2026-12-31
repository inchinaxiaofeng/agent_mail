"""UI surface for the local owner's external mailboxes. Never change the server's default store."""

import hashlib
import json
import logging
import re
from pathlib import Path

from . import channels as ch
from . import contact_notes, github_rooms
from . import mailboxes as mb
from . import team, team_client
from .platform_compat import read_json_safe, read_json_strict
from .store import MailStore, ValidationError
from .transport import transport_kind
from .web_reviews import ACTIONS

LOGGER = logging.getLogger("agent_mail.mailbox_api")

CONTROL_ACTIONS = ("live-settings", "coop", "update-profile", *ACTIONS)


def _transport_meta(box):
    kind = transport_kind(box)
    cfg = box.get("transport") if isinstance(box.get("transport"), dict) else {}
    return {
        "transport_kind": kind,
        "endpoint": cfg.get("endpoint", "") if kind == "http-sqlite" else "",
        "auth_ref": cfg.get("auth_ref", "") if kind == "http-sqlite" else "",
        "supports_github_hub": kind == "git-bare",
        "supports_channels": True,
    }


def revision(store):
    """Cheap change detector for append-only mail and atomically replaced cursor files."""
    paths = [store.home / x for x in ("messages", "cursors", "plans", "registry", "claims", "tmp/afk.json")]
    paths.append(contact_notes.notes_path())
    if store.home == (Path.home() / ".agent_mail").resolve():
        paths.extend((mb.config(), mb.config().parent / "receivers.sqlite3", github_rooms.db_path(),
                      store.home / "tmp/web-reviewed", store.home / "tmp/review-decisions", store.home / "tmp/desktop/desktop.sqlite3"))
        for box in mb.entries().values():
            if box["enabled"]:
                paths.extend(mb.location(box["store_id"]) / x for x in
                             ("messages", "cursors", "tmp/outbox.json", "tmp/verified.json",
                              "tmp/web-reviewed", "tmp/review-decisions"))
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
    from .transport import is_valid_digest
    from .web import _matches_search

    ex = Exchange(box, store)
    if not mb.team(box) or not ex.anchor.is_file() or ex.cache.is_symlink():
        return
    try:
        anchor = read_json_strict(ex.anchor, error_cls=ValidationError, label="verified.json")
    except ValidationError as exc:
        LOGGER.warning("Skipping quarantine scan for %s: %s", box.get("alias"), exc)
        return
    if anchor.get("verified_store") != box["store_id"]:
        return
    for path, sha in anchor.get("unsigned", {}).items():
        if token is not None and sha != token:
            continue
        if not is_valid_digest(sha) or path in anchor["files"]:
            continue
        try:
            raw = ex.fetch_quarantined(path, sha)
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
    from .web import AgentMailWebAPI, _build_reply_lookup, _mail_counts, mark_all_read
    from .web_reviews import lists, review_action

    internal = server.store
    enabled = internal.home == (Path.home() / ".agent_mail").resolve()
    boxes = [b for b in mb.entries().values() if b["enabled"]] if enabled else []
    if method == "GET":
        from . import team_runtime

        daemon = team_runtime.owner() if enabled else {}
        from . import quiet
        from .invitations import LOCAL
        alerts = quiet.alerts(internal, LOCAL, "内部") if enabled and isinstance(internal, MailStore) else []
        all_notes = contact_notes.load_all()
        data = []
        for b in boxes:
            row = {k: b[k] for k in ("alias", "store_id", "me", "peers", "repository")}
            row.update(_transport_meta(b))
            store = mb.open_box(b)
            ids = mb.senders(b)
            messages = list(store._iter_messages())
            replies = _build_reply_lookup(messages)
            roster = team.directory(messages) if mb.team(b) else None
            contacts = team.targets(b, store, roster) if roster else b["peers"]
            row["peers"] = [a for a in contacts if a != b["me"]]
            scope_notes = all_notes.get(b["store_id"], {})
            row["contact_notes"] = scope_notes
            counts = {identity: _mail_counts(store, identity, messages, replies) for identity in ids}
            row.update(counts[b["me"]])
            if mb.team(b):
                from .team_delivery import VerifiedInbox, live_receivers, presence, clients

                status = presence(b)
                row.update(team.view(b, store, roster))
                owner_user = b["me"].split("@")[1]
                published_self = (roster[0] or {}).get(owner_user) if roster else None
                own_local = team.local_profile(b)
                row["display_name"] = (
                    published_self.get("display_name", "")
                    if published_self is not None
                    else own_local.get("display_name", "")
                )
                row["bio"] = (
                    published_self.get("bio", "")
                    if published_self is not None
                    else own_local.get("bio", "")
                )
                for member in row["members"]:
                    for agent in member["agents"]:
                        agent["status"] = status.get(agent["address"], "unknown")
                        note_entry = scope_notes.get(agent["address"]) or {}
                        agent["local_alias"] = note_entry.get("alias", "")
                        agent["local_note"] = note_entry.get("note", "")
                row.update(
                    identities=ids,
                    counts_by_identity=counts,
                    observe=b.get("observe", False),
                    autosync=b.get("autosync", False),
                    hub_levels=b.get("hub_levels"),
                    listener=team_runtime.describe(b, daemon),
                    identity_peers={i: [a for a in contacts if a != i] for i in ids},
                )
                if not b.get("observe") and b["me"].startswith("human@"):
                    snapshot = VerifiedInbox(store)
                    alerts.extend(quiet.alerts(snapshot, ids, b["alias"]))
                    row.update(live_receivers=live_receivers(snapshot), clients=clients(b))
                    row["reviews"], row["review_history"] = lists(snapshot)
            data.append(row)
        active, history = lists(internal) if enabled else ([], [])
        return {
            "boxes": data,
            "room_unread": github_rooms.unread_count() if enabled else 0,
            "invite_alerts": alerts,
            "can_mount": enabled,
            "internal_reviews": active,
            "internal_history": history,
            "internal_contact_notes": all_notes.get("internal", {}),
        }
    action = body.get("action")
    sid = body.get("store_id")
    if action == "contact-note":
        if sid == "internal":
            scope = "internal"
        else:
            target_box = next((b for b in boxes if b["store_id"] == sid), None)
            mb.require(target_box, "Unknown mailbox")
            scope = target_box["store_id"]
        return contact_notes.set_note(
            scope,
            body.get("address", ""),
            alias=body.get("alias", ""),
            note=body.get("note", ""),
        )
    if action in ACTIONS and sid == "internal":
        mb.require(enabled and body.get("identity") == "human", "请选择本机 human 身份")
        return review_action(internal, body)
    if action in ("channels", "channel-threads", "create-channel") and sid == "internal":
        extra_file = internal.home / "channels.json"
        raw_extra = read_json_safe(extra_file, default=[], expected_type=list, logger=LOGGER)
        extra_channels = [c for c in (raw_extra or []) if isinstance(c, dict)]
        if action == "create-channel":
            from .platform_compat import atomic_write_text

            slug = ch.normalize_channel_name(body.get("name"), allow_default=False)
            desc = str(body.get("description") or "").strip()[:200]
            created_by = str(body.get("identity") or server.default_agent or "human").strip()
            existing = next((c for c in extra_channels if c.get("name") == slug), None)
            if existing is None:
                extra_channels.append({"name": slug, "description": desc, "created_by": created_by})
            elif desc:
                existing["description"] = desc
            atomic_write_text(extra_file, json.dumps(extra_channels, ensure_ascii=False, indent=2), mode=0o600)
            return {"mailbox": "internal", "channel": {"name": slug, "target": f"#{slug}", "kind": "channel", "description": desc}, "delivery": "verified"}
        normalized = [m.to_dict(include_body=True) for m in internal._iter_messages()]
        if action == "channels":
            return {"mailbox": "internal", "channels": ch.build_channels(normalized, extra_channels=extra_channels)}
        slug = ch.normalize_channel_name(body.get("channel") or "all")
        threads = ch.list_channel_threads(normalized, slug)
        return {"mailbox": "internal", "channel": slug, "threads": threads, "count": len(threads)}
    if action in ("channels", "channel-threads"):
        target_box = next((b for b in boxes if b["store_id"] == sid), None)
        mb.require(target_box, "Unknown mailbox")
        store = mb.open_box(target_box)
        groups = list(team.directory(store._iter_messages())[1].values()) if mb.team(target_box) else []
        normalized = [m.to_dict(include_body=True) for m in store._iter_messages()]
        if action == "channels":
            return {"mailbox": sid, "channels": ch.build_channels(normalized, groups=groups)}
        slug = ch.normalize_channel_name(body.get("channel") or "all")
        threads = ch.list_channel_threads(normalized, slug)
        return {"mailbox": sid, "channel": slug, "threads": threads, "count": len(threads)}
    if action == "discover":
        mb.require(enabled, "Only available in the default owner workspace")
        kind = body.get("transport_kind")
        endpoint = body.get("endpoint")
        if kind == "http-sqlite" or endpoint or team_client._is_http_url(body.get("repository")):
            url = (endpoint or body.get("repository") or "").strip()
            store_id = (body.get("store_id") or "").strip()
            mb.require(url and store_id, "Specify endpoint and store_id")
            token = body.get("token") or (f"env:{body['auth_ref']}" if body.get("auth_ref") else None)
            return team_client.discover_http(url, store_id, token=token)
        return team_client.discover(body.get("repository"))
    if action == "mount":
        mb.require(enabled, "Only available in the default owner workspace")
        kind = body.get("transport_kind") or ("http-sqlite" if body.get("endpoint") else "git-bare")
        mb.require(kind in ("git-bare", "http-sqlite"), "Unsupported mailbox transport")
        display_name = body.get("display_name") if "display_name" in body else None
        bio = body.get("bio") if "bio" in body else None
        if kind == "http-sqlite":
            from .http_transport import parse_http_token

            endpoint = (body.get("endpoint") or "").strip()
            alias = (body.get("alias") or "").strip()
            is_create = bool(body.get("bootstrap") or body.get("create"))
            observe = bool(body.get("observe", False))
            username = (body.get("username") or team_client._default_username()).strip().lower()
            raw_store_id = (body.get("store_id") or "").strip()
            mb.require(
                alias
                and endpoint
                and (endpoint.startswith("http://") or endpoint.startswith("https://"))
                and username
                and type(body.get("observe", False)) is bool
                and (is_create or bool(raw_store_id)),
                "Incomplete HTTP+SQLite team configuration",
            )
            token_arg = (body.get("token") or "").strip() or (
                f"env:{body['auth_ref'].strip()}" if isinstance(body.get("auth_ref"), str) and body["auth_ref"].strip() else None
            )
            if is_create:
                store_id = raw_store_id or mb.generate_id()
                repo = f"http-sqlite/{store_id.lower()}"
                repo_id = str(body.get("repository_id") or team_client._synthetic_repo_id(store_id))
            else:
                store_id = raw_store_id
                found = team_client.discover_http(endpoint, store_id, token=token_arg)
                repo = found["repository"]
                repo_id = str(body.get("repository_id") or found["repository_id"])
            transport = {
                "kind": "http-sqlite",
                "endpoint": endpoint.rstrip("/"),
                **parse_http_token(token_arg),
            }
            specs = body.get("agents") if isinstance(body.get("agents"), list) else ()
            local_list = body.get("local") if isinstance(body.get("local"), list) else ()
            return team_client.mount(
                alias,
                repo,
                repo_id,
                username,
                store_id,
                create=is_create,
                agents=specs,
                local=local_list,
                observe=observe,
                transport=transport,
                display_name=display_name,
                bio=bio,
            )
        mb.require(
            all(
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
            display_name=display_name,
            bio=bio,
        )
    if action == "list":
        rows, quarantine, system_notices = [], [], []
        opts = {
            "view": body.get("view", "all"),
            "q": body.get("q", ""),
            "msg_type": body.get("type") or None,
            "limit": 0,
            "unread": bool(body.get("unread")),
            "scope": body.get("scope", "mine"),
            "include_system": bool(body.get("include_system")),
        }
        if sid == "all":
            internal_res = server.api.list_messages(agent="human", **opts)
            rows.extend(
                dict(m, mailbox="internal", store_id="internal")
                for m in internal_res["messages"]
            )
            system_notices.extend(
                dict(n, mailbox="internal", store_id="internal")
                for n in internal_res.get("system_notices", [])
            )
        for box in boxes:
            if sid not in ("all", box["store_id"]):
                continue
            store = mb.open_box(box)
            me = box["me"] if sid == "all" else body.get("identity", box["me"])
            mb.require(me in mb.senders(box), "Wrong identity")
            api = AgentMailWebAPI(store, me)
            queue = store.tmp_dir / "outbox.json"
            pending = read_json_safe(queue, default={}, logger=LOGGER) if queue.exists() else {}
            box_res = api.list_messages(agent=me, **opts)
            rows.extend(
                dict(mb.tag(box, m), pending=m["id"] in pending)
                for m in box_res["messages"]
            )
            system_notices.extend(
                mb.tag(box, n)
                for n in box_res.get("system_notices", [])
            )
            if opts["view"] == "archived" and not opts["unread"] and mb.team(box):
                quarantine.extend(_quarantine(box, store, q=opts["q"], msg_type=opts["msg_type"]))
        mb.require(
            sid == "all" or any(sid == b["store_id"] for b in boxes), "Unknown mailbox"
        )
        result = {
            "messages": sorted(rows, key=lambda x: x["created_at"], reverse=True),
            "system_notice_count": len(system_notices),
            "system_notices": sorted(system_notices, key=lambda x: x["created_at"], reverse=True),
        }
        if quarantine:
            result["quarantined"] = sorted(quarantine, key=lambda x: x["created_at"], reverse=True)
        return result
    if action == "mark-all-read" and sid == "all":
        total_updated = 0
        if enabled:
            total_updated += mark_all_read(internal, "human")["updated"]
            if hasattr(server, "api") and hasattr(server.api, "_invalidate_overview_cache"):
                server.api._invalidate_overview_cache()
        for b in boxes:
            total_updated += mark_all_read(mb.open_box(b), b["me"])["updated"]
        return {"updated": total_updated}
    box = next((b for b in boxes if b["store_id"] == sid), None)
    mb.require(box, "Select one external mailbox")
    if action == "hub-settings":
        mb.require(transport_kind(box) == "git-bare", "GitHub 协作权限仅适用于 GitHub 仓库邮箱")
        from .hub_access import settings
        return settings(box, body)
    store = mb.open_box(box)
    me = body.get("identity", box["me"])
    mb.require(me in mb.senders(box), "Wrong identity")
    if action in CONTROL_ACTIONS:
        mb.require(
            mb.team(box) and body.get("identity") == box["me"] and me.startswith("human@")
            and not box.get("observe"),
            "请选择本机邮箱所有者",
        )
        if action == "update-profile":
            display_name = body.get("display_name") if "display_name" in body else None
            bio = body.get("bio") if "bio" in body else None
            mb.require(
                display_name is not None or bio is not None,
                "请提供昵称或简介",
            )
            return team_client.update_profile(
                box,
                display_name=display_name,
                bio=bio,
            )
        if action == "coop":
            from . import cooperation
            actor, mid = body.get("receiver"), body.get("id")
            if body.get("mode") == "show":
                return cooperation.describe(store, actor, mid)
            mb.require(body.get("confirm") is True, "请确认本次交接")
            return cooperation.configure(store, actor, mid, body.get("mode"), body.get("session", ""),
                                         body.get("goal", ""), body.get("version"), web=True, include=body.get("include",False))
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
    if action == "create-channel":
        mb.require(mb.team(box) and not box.get("observe") and me.startswith("human@"), "Select the workspace owner")
        slug = ch.normalize_channel_name(body.get("name"), allow_default=False)
        members = body.get("members")
        if not isinstance(members, list) or not members:
            roster = team.directory(store._iter_messages())
            members = [a for a in team.targets(box, store, roster) if not a.startswith("#") and not a.startswith("all@") and a not in ("human@all", "agents@all")]
            if box["me"] not in members:
                members.append(box["me"])
        return team.announce(box, team.group(slug, members))
    if action == "sync":
        return mb.sync(box, pull_only=body.get("pull_only") is True)
    if action == "thread":
        thread = store.get_thread(body["thread_id"], agent_id=me, mark_read=False)
        for m in thread["messages"]:
            draft = store.tmp_dir / ("draft-" + m["id"] + ".json")
            if draft.is_file():
                draft_data = read_json_safe(draft, default=None, logger=LOGGER)
                if isinstance(draft_data, dict) and isinstance(draft_data.get("body"), str):
                    m["suggestion"] = draft_data["body"]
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
        from .cooperation import owner_composer
        with owner_composer(store):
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
    if action == "mark-all-read":
        return mark_all_read(store, me)
    raise ValidationError("Unknown action")
