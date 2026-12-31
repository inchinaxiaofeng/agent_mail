"""Versioned REST & event protocol layer (/api/v1/*) for Agent Mail.

Provides a clean, mailbox-addressed API so local Web UI, desktop HUDs, and
external frontends can talk to Agent Mail without coupling to legacy routes.
Host-sensitive routes (hub-settings, availability, policy) are intentionally
excluded and remain strictly local-only.
"""

from __future__ import annotations

from http import HTTPStatus
import json
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

from . import __version__, channels as ch, contact_notes, mailboxes as mb, team, team_client
from .mailbox_api import revision
from .models import CursorState, utc_now_iso
from .store import MailStore, NotFoundError, ValidationError, _build_reply_lookup
from .sync import _file_lock
from .transport import transport_kind

API_VERSION = "v1"
CAPABILITIES = [
    "mailboxes",
    "messages",
    "threads",
    "channels",
    "contacts",
    "contact_notes",
    "profile",
    "mark_all_read",
    "sync",
    "events_poll",
    "events_sse",
]
VALID_STATE_ACTIONS = ("read", "unread", "archive", "unarchive", "ack")
MAX_EVENT_WAIT_SECONDS = 30.0


def _external_enabled(server: Any) -> bool:
    return server.store.home == (Path.home() / ".agent_mail").resolve()


def _enabled_boxes(server: Any) -> List[Dict[str, Any]]:
    if not _external_enabled(server):
        return []
    return [b for b in mb.entries().values() if b["enabled"]]


def _resolve_mailbox(
    server: Any,
    mailbox_key: str,
) -> Tuple[str, MailStore, str, Optional[Dict[str, Any]]]:
    """Resolve 'internal' or an enabled external mailbox alias / store_id."""
    if mailbox_key == "internal":
        return "internal", server.store, server.default_agent, None
    for box in _enabled_boxes(server):
        if mailbox_key in (box["alias"], box["store_id"]):
            store = mb.open_box(box)
            return box["store_id"], store, box["me"], box
    raise NotFoundError(f"Unknown mailbox: {mailbox_key}")


def _resolve_agent_for_mailbox(
    requested: Optional[str],
    default_agent: str,
    box: Optional[Dict[str, Any]],
) -> str:
    if not requested:
        return default_agent
    if box is not None:
        if requested not in mb.senders(box):
            raise ValidationError(f"Unknown identity {requested!r} for mailbox {box['alias']!r}")
    return requested


def _parse_wait(qs: Dict[str, List[str]]) -> float:
    values = qs.get("wait")
    if not values or values[0].strip() == "":
        return 0.0
    try:
        val = float(values[0].strip())
    except ValueError as exc:
        raise ValidationError("Query parameter 'wait' must be a number") from exc
    if val < 0:
        raise ValidationError("Query parameter 'wait' must be >= 0")
    return min(val, MAX_EVENT_WAIT_SECONDS)


def _poll_revision(store: MailStore, since: Optional[str], wait: float) -> Tuple[str, bool]:
    current = revision(store)
    if not since or current != since or wait <= 0:
        return current, bool(since and current != since)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        time.sleep(min(0.05, max(0.0, remaining)))
        current = revision(store)
        if current != since:
            return current, True
    return current, False


def _filter_after_cursor(
    store: MailStore,
    messages: List[Dict[str, Any]],
    after: Optional[str],
) -> List[Dict[str, Any]]:
    if not after:
        return messages
    cursor_key: Optional[Tuple[str, str]] = None
    for msg in store._iter_messages(reverse=False):
        if msg.id == after:
            cursor_key = (msg.created_at, msg.id)
            break
    if cursor_key is not None:
        return [
            m
            for m in messages
            if (str(m.get("created_at") or ""), str(m.get("id") or "")) > cursor_key
        ]
    return [m for m in messages if str(m.get("id") or "") > after]


def _update_cursor_remove(
    store: MailStore,
    agent_id: str,
    msg_id: str,
    *,
    remove_read: bool = False,
    remove_archive: bool = False,
) -> Dict[str, Any]:
    store._ensure_initialized()
    clean_agent = store._validate_agent_id(agent_id)
    msg, _ = store._resolve_message(msg_id)
    with _file_lock(store.tmp_dir / "cursor.lock"):
        cursor_file = store._cursor_path(clean_agent)
        if cursor_file.exists():
            try:
                state = CursorState.from_dict(store._read_json(cursor_file))
                state.agent_id = clean_agent
                state.node = store.node
            except (ValidationError, ValueError, TypeError):
                from .platform_compat import quarantine_corrupt_file
                quarantine_corrupt_file(cursor_file)
                state = CursorState(agent_id=clean_agent, node=store.node)
        else:
            state = CursorState(agent_id=clean_agent, node=store.node)
        read_set = set(state.read_ids)
        archived_set = set(state.archived_ids)
        if remove_read:
            read_set.discard(msg.id)
        if remove_archive:
            archived_set.discard(msg.id)
        state.read_ids = sorted(read_set)
        state.archived_ids = sorted(archived_set)
        state.updated_at = utc_now_iso()
        store._atomic_write_json(cursor_file, state.to_dict())
    return {
        "agent_id": clean_agent,
        "node": store.node,
        "updated_ids": [msg.id],
        "read": not remove_read and msg.id in read_set,
        "ack": msg.id in set(state.acked_ids),
        "archive": not remove_archive and msg.id in archived_set,
        "updated_at": state.updated_at,
    }


def _list_mailboxes(server: Any) -> Dict[str, Any]:
    from .web import _mail_counts

    internal_store = server.store
    internal_msgs = list(internal_store._iter_messages())
    internal_replies = _build_reply_lookup(internal_msgs)
    internal_counts = _mail_counts(internal_store, server.default_agent, internal_msgs, internal_replies)
    items: List[Dict[str, Any]] = [
        {
            "id": "internal",
            "alias": "internal",
            "kind": "internal",
            "transport": "local",
            "supports_github_hub": False,
            "me": server.default_agent,
            "observe": False,
            **internal_counts,
        }
    ]
    for box in _enabled_boxes(server):
        store = mb.open_box(box)
        msgs = list(store._iter_messages())
        replies = _build_reply_lookup(msgs)
        counts = _mail_counts(store, box["me"], msgs, replies)
        tk = transport_kind(box)
        tcfg = box.get("transport") if isinstance(box.get("transport"), dict) else {}
        items.append(
            {
                "id": box["store_id"],
                "alias": box["alias"],
                "store_id": box["store_id"],
                "kind": "team" if mb.team(box) else "external",
                "transport": tk,
                "endpoint": tcfg.get("endpoint", "") if tk == "http-sqlite" else "",
                "supports_github_hub": tk == "git-bare",
                "repository": box["repository"],
                "me": box["me"],
                "identities": mb.senders(box),
                "observe": bool(box.get("observe", False)),
                **counts,
            }
        )
    return {
        "mailboxes": items,
        "revision": revision(server.store),
    }


def _list_contacts(
    server: Any,
    mailbox_id: str,
    store: MailStore,
    box: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    scope_notes = contact_notes.get_scope(mailbox_id)
    if box is None:
        peers = server.api.list_peers()["peers"]
        return {
            "mailbox": "internal",
            "contacts": peers,
            "contact_notes": scope_notes,
        }
    if mb.team(box):
        messages = list(store._iter_messages())
        roster = team.directory(messages)
        view = team.view(box, store, roster)
        contacts: List[Dict[str, Any]] = []
        for member in view.get("members", []):
            for agent in member.get("agents", []):
                entry = scope_notes.get(agent["address"]) or {}
                enriched = dict(
                    agent,
                    username=member.get("username", ""),
                    display_name=member.get("display_name", ""),
                    bio=member.get("bio", ""),
                    local_alias=entry.get("alias", ""),
                    local_note=entry.get("note", ""),
                )
                agent["local_alias"] = enriched["local_alias"]
                agent["local_note"] = enriched["local_note"]
                contacts.append(enriched)
        return {
            "mailbox": box["store_id"],
            "alias": box["alias"],
            "contacts": contacts,
            "members": view.get("members", []),
            "groups": view.get("groups", []),
            "contact_notes": scope_notes,
        }
    contacts = []
    for peer in box.get("peers", []):
        entry = scope_notes.get(peer) or {}
        contacts.append(
            {
                "address": peer,
                "local_alias": entry.get("alias", ""),
                "local_note": entry.get("note", ""),
            }
        )
    return {
        "mailbox": box["store_id"],
        "alias": box["alias"],
        "contacts": contacts,
        "contact_notes": scope_notes,
    }


def handle_v1_request(
    handler: Any,
    method: str,
    segments: List[str],
    qs: Dict[str, List[str]],
) -> Optional[Tuple[int, Any]]:
    """Dispatch /api/v1/* routes.

    Returns (status, json_payload), or None if the handler already wrote the
    response directly (e.g. SSE stream).
    """
    from .web import (
        AgentMailWebAPI,
        _HTTPError,
        _body_bool,
        _body_optional_str,
        _body_str,
        _query_bool,
        _query_int,
        _query_str,
    )

    server = handler.web_server

    # GET /api/v1/health
    if segments == ["api", "v1", "health"] and method in ("GET", "HEAD"):
        return HTTPStatus.OK, {
            "ok": True,
            "version": __version__,
            "api_version": API_VERSION,
            "mode": "local_gateway",
            "auth_required": bool(server.api_token),
            "capabilities": list(CAPABILITIES),
        }

    # GET /api/v1/events
    if segments == ["api", "v1", "events"] and method == "GET":
        since = _query_str(qs, "since")
        wait = _parse_wait(qs)
        rev, changed = _poll_revision(server.store, since, wait)
        accept = handler.headers.get("Accept", "")
        if "text/event-stream" in accept:
            event_data = json.dumps({"revision": rev, "changed": changed}, ensure_ascii=False)
            payload = f"event: revision\ndata: {event_data}\n\n".encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Content-Length", str(len(payload)))
            handler._write_cors_headers()
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
            return None
        return HTTPStatus.OK, {"revision": rev, "changed": changed}

    # GET /api/v1/mailboxes
    if segments == ["api", "v1", "mailboxes"] and method in ("GET", "HEAD"):
        return HTTPStatus.OK, _list_mailboxes(server)

    # /api/v1/mailboxes/<mailbox>/...
    if len(segments) >= 5 and segments[:3] == ["api", "v1", "mailboxes"]:
        mailbox_key = segments[3]
        mailbox_id, store, default_agent, box = _resolve_mailbox(server, mailbox_key)
        tail = segments[4:]

        # GET /api/v1/mailboxes/<mailbox>/messages
        if tail == ["messages"] and method in ("GET", "HEAD"):
            agent = _resolve_agent_for_mailbox(_query_str(qs, "agent"), default_agent, box)
            view = _query_str(qs, "view", "all") or "all"
            scope = _query_str(qs, "scope", "mine") or "mine"
            unread = _query_bool(qs, "unread", default=False)
            after = _query_str(qs, "after")
            channel = _query_str(qs, "channel")
            q = _query_str(qs, "q")
            limit = _query_int(qs, "limit", default=100, minimum=0)
            include_system = _query_bool(qs, "include_system", default=False)
            api = server.api if box is None else AgentMailWebAPI(store, agent)
            listed = api.list_messages(
                agent=agent,
                view=view,
                unread=unread,
                q=q,
                limit=0,
                scope=scope,
                include_system=include_system,
            )
            msgs = _filter_after_cursor(store, listed["messages"], after)
            if channel:
                slug = ch.normalize_channel_name(channel)
                ch_tids = {t["thread_id"] for t in ch.list_channel_threads([m.to_dict(include_body=True) for m in store._iter_messages()], slug)}
                msgs = [m for m in msgs if (m.get("thread_id") or m.get("id")) in ch_tids]
            if limit > 0:
                msgs = msgs[:limit]
            next_cursor = msgs[0]["id"] if msgs else after
            return HTTPStatus.OK, {
                "mailbox": mailbox_id,
                "agent": agent,
                "messages": msgs,
                "count": len(msgs),
                "next_cursor": next_cursor,
                "revision": revision(server.store),
            }

        # POST /api/v1/mailboxes/<mailbox>/messages
        if tail == ["messages"] and method == "POST":
            body = handler._read_json_body(allow_empty=False)
            if "availability_command" in body:
                raise _HTTPError(
                    HTTPStatus.FORBIDDEN,
                    "Availability control is local-only",
                    code="forbidden",
                )
            if box is None:
                payload = dict(body)
                if not payload.get("from_agent") and not payload.get("from"):
                    payload["from_agent"] = _body_optional_str(body, "agent") or default_agent
                created = server.api.create_message(payload)
                return HTTPStatus.CREATED, {"mailbox": "internal", **created}

            mb.require(not box.get("observe"), "Read-only mailbox")
            sender = _resolve_agent_for_mailbox(
                _body_optional_str(body, "from_agent")
                or _body_optional_str(body, "from")
                or _body_optional_str(body, "agent"),
                default_agent,
                box,
            )
            raw_to = body.get("to")
            if isinstance(raw_to, str):
                recipients = [raw_to.strip()] if raw_to.strip() else []
            elif isinstance(raw_to, list):
                recipients = [str(x).strip() for x in raw_to if isinstance(x, str) and x.strip()]
            else:
                recipients = []
            mb.require(len(recipients) == 1, "External mailbox requires exactly one recipient")
            mb.require(not body.get("cc"), "External mailbox does not support cc")
            text = _body_str(body, "body", "")
            mb.require(text.strip(), "Empty body")
            kind = _body_str(body, "type", "note") or "note"
            mb.require(
                kind in ("handoff", "status", "decision", "note", "question"),
                "Invalid mail type",
            )
            sent = store.send_message(
                sender,
                recipients,
                _body_str(body, "subject", ""),
                text,
                msg_type=kind,
                reply_to=_body_optional_str(body, "reply_to"),
                expects_reply=kind == "handoff" or _body_bool(body, "expects_reply", False),
            )
            return HTTPStatus.CREATED, {"mailbox": mailbox_id, "message": sent}

        # GET /api/v1/mailboxes/<mailbox>/threads/<thread_id>
        if len(tail) == 2 and tail[0] == "threads" and method in ("GET", "HEAD"):
            thread_id = tail[1]
            agent = _resolve_agent_for_mailbox(_query_str(qs, "agent"), default_agent, box)
            mark_read = _query_bool(qs, "mark_read", default=False)
            thread = store.get_thread(thread_id, agent_id=agent, mark_read=mark_read)
            return HTTPStatus.OK, {"mailbox": mailbox_id, **thread}

        # POST /api/v1/mailboxes/<mailbox>/messages/<msg_id>/state
        if len(tail) == 3 and tail[0] == "messages" and tail[2] == "state" and method == "POST":
            msg_id = tail[1]
            body = handler._read_json_body(allow_empty=False)
            action = (_body_optional_str(body, "action") or _body_optional_str(body, "flag") or "").lower()
            if action not in VALID_STATE_ACTIONS:
                raise ValidationError(
                    f"Invalid state action {action!r}; expected one of {VALID_STATE_ACTIONS}"
                )
            agent = _resolve_agent_for_mailbox(_body_optional_str(body, "agent"), default_agent, box)
            force = _body_bool(body, "force", False)
            reason = _body_str(body, "reason", "")
            if action == "unread":
                cursor = _update_cursor_remove(store, agent, msg_id, remove_read=True)
            elif action == "unarchive":
                cursor = _update_cursor_remove(store, agent, msg_id, remove_archive=True)
            else:
                cursor = store.mark_messages(
                    agent_id=agent,
                    msg_ids=[msg_id],
                    read=True,
                    ack=(action == "ack"),
                    archive=(action == "archive"),
                    force=force,
                    reason=reason,
                )
            return HTTPStatus.OK, {"mailbox": mailbox_id, "action": action, "cursor": cursor}

        # GET /api/v1/mailboxes/<mailbox>/channels
        if tail == ["channels"] and method in ("GET", "HEAD"):
            all_msgs = list(store._iter_messages())
            groups = list(team.directory(all_msgs)[1].values()) if box is not None and mb.team(box) else []
            normalized = [m.to_dict(include_body=True) for m in all_msgs]
            return HTTPStatus.OK, {
                "mailbox": mailbox_id,
                "channels": ch.build_channels(normalized, groups=groups),
            }

        # POST /api/v1/mailboxes/<mailbox>/channels
        if tail == ["channels"] and method == "POST":
            body = handler._read_json_body(allow_empty=False)
            slug = ch.normalize_channel_name(body.get("name"), allow_default=False)
            mb.require(box is not None and mb.team(box) and not box.get("observe"), "Writable team mailbox required")
            members = body.get("members")
            if not members:
                roster = team.directory(store._iter_messages())
                members = [a for a in team.targets(box, store, roster) if not a.startswith("#") and not a.startswith("all@") and a not in ("human@all", "agents@all")]
                if box["me"] not in members:
                    members.append(box["me"])
            announced = team.announce(box, team.group(slug, list(members)))
            return HTTPStatus.CREATED, {
                "mailbox": mailbox_id,
                "channel": {"name": slug, "target": f"#{slug}", "kind": "group", "members": sorted(set(members))},
                "delivery": announced.get("delivery", "verified"),
            }

        # GET /api/v1/mailboxes/<mailbox>/channels/<name>/threads
        if len(tail) == 3 and tail[0] == "channels" and tail[2] == "threads" and method in ("GET", "HEAD"):
            slug = ch.normalize_channel_name(tail[1])
            normalized = [m.to_dict(include_body=True) for m in store._iter_messages()]
            threads = ch.list_channel_threads(normalized, slug)
            return HTTPStatus.OK, {"mailbox": mailbox_id, "channel": slug, "threads": threads, "count": len(threads)}

        # GET /api/v1/mailboxes/<mailbox>/profile
        if tail == ["profile"] and method in ("GET", "HEAD"):
            if box is not None and mb.team(box):
                roster = team.directory(store._iter_messages())
                owner_user = box["me"].split("@")[1]
                published = (roster[0] or {}).get(owner_user)
                own_local = team.local_profile(box)
                return HTTPStatus.OK, {
                    "mailbox": mailbox_id,
                    "agent": box["me"],
                    "username": owner_user,
                    "display_name": published.get("display_name", "") if published is not None else own_local.get("display_name", ""),
                    "bio": published.get("bio", "") if published is not None else own_local.get("bio", ""),
                }
            return HTTPStatus.OK, {
                "mailbox": mailbox_id,
                "agent": default_agent,
                "username": default_agent,
                "display_name": "",
                "bio": "",
            }

        # PUT /api/v1/mailboxes/<mailbox>/profile
        if tail == ["profile"] and method == "PUT":
            mb.require(box is not None and mb.team(box) and not box.get("observe") and box["me"].startswith("human@"), "Writable team owner mailbox required")
            body = handler._read_json_body(allow_empty=False)
            display_name = body.get("display_name") if "display_name" in body else None
            bio = body.get("bio") if "bio" in body else None
            mb.require(display_name is not None or bio is not None, "Provide display_name or bio")
            res = team_client.update_profile(box, display_name=display_name, bio=bio)
            return HTTPStatus.OK, {"mailbox": mailbox_id, "agent": box["me"], **res}

        # GET /api/v1/mailboxes/<mailbox>/contacts
        if tail == ["contacts"] and method in ("GET", "HEAD"):
            return HTTPStatus.OK, _list_contacts(server, mailbox_id, store, box)

        # PUT /api/v1/mailboxes/<mailbox>/contacts/<addr>/note
        if len(tail) == 3 and tail[0] == "contacts" and tail[2] == "note" and method == "PUT":
            addr = tail[1]
            body = handler._read_json_body(allow_empty=False)
            alias = _body_str(body, "alias", "")
            note = _body_str(body, "note", "")
            res = contact_notes.set_note(mailbox_id, addr, alias=alias, note=note)
            return HTTPStatus.OK, res

        # POST /api/v1/mailboxes/<mailbox>/mark-all-read
        if tail == ["mark-all-read"] and method == "POST":
            from .web import mark_all_read

            body = handler._read_json_body(allow_empty=True)
            agent = _resolve_agent_for_mailbox(
                _body_optional_str(body, "agent"), default_agent, box
            )
            res = mark_all_read(store, agent)
            if box is None:
                server.api._invalidate_overview_cache()
            return HTTPStatus.OK, {
                "mailbox": mailbox_id,
                "agent": agent,
                "updated": res["updated"],
                "updated_ids": res["updated_ids"],
                "revision": revision(server.store),
            }

        # POST /api/v1/mailboxes/<mailbox>/sync
        if tail == ["sync"] and method == "POST":
            body = handler._read_json_body(allow_empty=True)
            if box is None:
                return HTTPStatus.OK, {"mailbox": "internal", **server.api.sync(body)}
            return HTTPStatus.OK, {
                "mailbox": mailbox_id,
                **mb.sync(box, pull_only=_body_bool(body, "pull_only", False)),
            }

    raise _HTTPError(HTTPStatus.NOT_FOUND, "API v1 endpoint not found", code="not_found")
