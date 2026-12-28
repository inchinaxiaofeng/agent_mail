"""People-first chat & dedicated @all temporary group chat over Agent Mail.

Maps all non-archived, non-directory emails cleanly into two views:
1. ``mode="direct"`` (Chat page — Contact/People-first):
   - Left list contains ONLY real people (team addresses grouped by account,
     e.g. ``agy@inchinaxiaofeng`` + ``codex@inchinaxiaofeng`` -> ``inchinaxiaofeng``;
     internal agents grouped by agent ID: ``cc``, ``agy``, ``codex``).
   - Default ``scope="me"`` collects EVERY email between that contact and me
     (direct 1-on-1, CC, multi-recipient, AND ``@all`` broadcasts sent by that
     contact to me).
   - Optional ``scope="all"`` inside a contact window additionally shows that
     contact's exchanges with other teammates in the shared mailbox, giving
     100% email coverage without cluttering the contact list with ``A ↔ B`` pairs.
2. ``mode="groups"`` (Dedicated ``群聊 @all`` temporary group chat page):
   - Pinned ``group:all`` channel aggregating all ``@all`` / ``all@all`` /
     ``human@all`` / ``agents@all`` / ``all`` / ``#group`` / ``@plan`` broadcasts.
   - Per-topic temporary group chat rooms (``thread:<tid>``) for each broadcast
     thread (including all replies) and multi-party (>=3 people) thread.

Backed by the incremental SQLite index with backward pagination so memory and
bandwidth stay bounded.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .models import Message, parse_recipient_address
from .search import SearchIndex, _message_flags
from .store import MailStore, _build_reply_lookup, message_requires_reply

_RE_PREFIX_RE = re.compile(r"^(?:\s*re\s*[:：]\s*)+", re.IGNORECASE)
_DIRECTORY_REF = "amail:directory:v1"


def is_broadcast_target(addr: str) -> bool:
    """Return True for group/broadcast targets (all, @all, all@all, human@all, #group, @plan)."""
    clean = (addr or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low in ("all", "*", "@all", "all@all", "human@all", "agents@all"):
        return True
    if low.startswith("#") or low.startswith("@plan"):
        return True
    if low.endswith("@all"):
        return True
    return False


def _is_person_broadcast(addr: str) -> Optional[str]:
    """Return account name for ``all@<user>`` (broadcast to one person's agents)."""
    low = (addr or "").strip().lower()
    if low.startswith("all@") and low != "all@all":
        acct = low[4:].strip()
        return acct or None
    return None


def person_key_for(addr: str) -> Optional[str]:
    """Map an address to its person-level bucket, or None for global broadcasts."""
    clean = (addr or "").strip()
    if not clean or is_broadcast_target(clean):
        return None
    pb = _is_person_broadcast(clean)
    if pb:
        return pb
    base, _session = parse_recipient_address(clean)
    if not base or is_broadcast_target(base):
        return None
    if "@" in base:
        _agent_part, account = base.split("@", 1)
        account = account.strip().lower()
        return account or None
    return base.strip().lower()


def _display_for_addr(addr: str) -> str:
    pb = _is_person_broadcast(addr)
    if pb:
        return pb
    base, _ = parse_recipient_address(addr)
    if "@" in base:
        return base.split("@", 1)[1]
    return base


def _clean_subject(subject: str) -> str:
    cleaned = _RE_PREFIX_RE.sub("", subject or "").strip()
    return cleaned or subject or "（无主题）"


def _is_directory_message(msg: Message) -> bool:
    return _DIRECTORY_REF in (msg.refs or [])


def _my_scope(
    current_identity: str,
    my_identities: Optional[Sequence[str]] = None,
) -> Tuple[Set[str], Set[str]]:
    identities = {
        (x or "").strip()
        for x in (my_identities or [current_identity])
        if (x or "").strip()
    }
    identities.add(current_identity.strip())
    identities_lower = {x.lower() for x in identities}
    accounts_lower = {
        x.split("@", 1)[1].lower() for x in identities if "@" in x and x.split("@", 1)[1]
    }
    return identities_lower, accounts_lower


def _addr_is_mine(addr: str, my_identities_lower: Set[str], my_accounts_lower: Set[str]) -> bool:
    pb = _is_person_broadcast(addr)
    if pb and pb in my_accounts_lower:
        return True
    base, _ = parse_recipient_address(addr)
    low = (base or "").strip().lower()
    if not low:
        return False
    if low in my_identities_lower:
        return True
    if my_accounts_lower and "@" in low:
        return low.split("@", 1)[1] in my_accounts_lower
    return False


def _load_pending_ids(store: MailStore) -> Set[str]:
    queue = store.tmp_dir / "outbox.json"
    if not queue.is_file():
        return set()
    try:
        data = json.loads(queue.read_text(encoding="utf-8"))
        return set(data.keys()) if isinstance(data, dict) else set()
    except Exception:
        return set()


def _broadcast_targets_in_msg(msg: Message) -> List[str]:
    out: List[str] = []
    for r in [*msg.to, *msg.cc]:
        if is_broadcast_target(r) and r not in out:
            out.append(r)
    return out


def _is_addressed_to_me_or_broadcast(
    msg: Message,
    current_identity: str,
    my_identities_lower: Set[str],
    my_accounts_lower: Set[str],
    agent_plans: Set[str],
) -> bool:
    recips = [*msg.to, *msg.cc]
    for r in recips:
        if _addr_is_mine(r, my_identities_lower, my_accounts_lower):
            return True
        if r.lower() in ("all", "*", "@all", "all@all"):
            return True
        if r.startswith("@plan:") and r[6:] in agent_plans:
            return True
        if r == "@plan" and msg.plan_id and msg.plan_id in agent_plans:
            return True
    if "@" in current_identity:
        from .team import includes

        for ident in my_identities_lower:
            if "@" in ident and any(includes(r, ident, msg.refs) for r in msg.to):
                return True
    return False


def _message_read_state(
    msg: Message,
    current_identity: str,
    my_identities: Sequence[str],
    read_ids: Set[str],
    acked_ids: Set[str],
    archived_ids: Set[str],
    unread_overrides: Set[str],
    reply_lookup: Any,
    *,
    auto_read_replied: bool,
) -> Tuple[bool, bool, bool, bool, bool, bool]:
    is_read, is_acked, is_archived = _message_flags(
        msg, current_identity, read_ids, acked_ids, archived_ids
    )
    is_replied = reply_lookup.is_replied(msg, current_identity)
    replied_by_agent = False
    if not is_replied:
        for ident in my_identities:
            if ident != current_identity and reply_lookup.is_replied(msg, ident):
                replied_by_agent = True
                break
    if msg.id in unread_overrides:
        is_read = False
    elif auto_read_replied and (is_replied or replied_by_agent):
        is_read = True
    needs_reply = message_requires_reply(msg, current_identity) and not (is_replied or replied_by_agent)
    return is_read, is_acked, is_archived, (is_replied or replied_by_agent), needs_reply, replied_by_agent


def _analyze_group_threads(
    all_msgs: Sequence[Message],
    archived_ids: Set[str],
    my_ids_lower: Set[str],
    my_accounts_lower: Set[str],
) -> Dict[str, Dict[str, Any]]:
    """Identify broadcast (@all / #group / @plan) and multi-party (>=3 people) threads."""
    threads: Dict[str, List[Message]] = {}
    for m in all_msgs:
        if m.id in archived_ids or _is_directory_message(m):
            continue
        tid = m.thread_id or m.id
        threads.setdefault(tid, []).append(m)

    group_threads: Dict[str, Dict[str, Any]] = {}
    for tid, tmsgs in threads.items():
        tmsgs_chrono = sorted(tmsgs, key=lambda x: (x.created_at, x.id))
        root = next((x for x in tmsgs_chrono if x.id == tid), tmsgs_chrono[0])
        broadcast_tags: List[str] = []
        distinct_non_mine: Set[str] = set()
        involves_mine = False
        for m in tmsgs_chrono:
            for bt in _broadcast_targets_in_msg(m):
                if bt not in broadcast_tags:
                    broadcast_tags.append(bt)
            for addr in [m.from_agent, *m.to, *m.cc]:
                if _addr_is_mine(addr, my_ids_lower, my_accounts_lower):
                    involves_mine = True
                else:
                    pk = person_key_for(addr)
                    if pk:
                        distinct_non_mine.add(pk)

        if broadcast_tags or (involves_mine and len(distinct_non_mine) >= 2) or len(distinct_non_mine) >= 3:
            group_threads[tid] = {
                "thread_id": tid,
                "display_name": _clean_subject(root.subject),
                "broadcast_tags": broadcast_tags,
                "is_broadcast": bool(broadcast_tags),
                "involves_me": involves_mine or bool(broadcast_tags),
                "msg_ids": {m.id for m in tmsgs},
            }
    return group_threads


def _contact_relation_for_message(
    msg: Message,
    current_identity: str,
    my_ids_lower: Set[str],
    my_accounts_lower: Set[str],
    agent_plans: Set[str],
) -> Tuple[List[Tuple[str, str, str]], List[Tuple[str, str, str]]]:
    """Return ``(with_me_contacts, other_only_contacts)`` as ``(person_key, display_name, agent_addr)``.

    - ``with_me_contacts``: contacts who sent ``msg`` to me (direct, CC, multi-person,
      or ``@all`` broadcast) OR contacts to whom I/my agents sent ``msg``.
    - ``other_only_contacts``: contacts participating in ``msg`` when neither side is me.
    """
    from_mine = _addr_is_mine(msg.from_agent, my_ids_lower, my_accounts_lower)
    with_me: List[Tuple[str, str, str]] = []
    other_only: List[Tuple[str, str, str]] = []
    seen_me: Set[str] = set()
    seen_other: Set[str] = set()

    if from_mine:
        for r in [*msg.to, *msg.cc]:
            if _addr_is_mine(r, my_ids_lower, my_accounts_lower):
                continue
            pk = person_key_for(r)
            if pk and pk not in seen_me:
                seen_me.add(pk)
                base_r, _ = parse_recipient_address(r)
                with_me.append((pk, _display_for_addr(r), base_r))
        return with_me, other_only

    addressed_to_me = _is_addressed_to_me_or_broadcast(
        msg, current_identity, my_ids_lower, my_accounts_lower, agent_plans
    )
    sender_pk = person_key_for(msg.from_agent)
    if addressed_to_me:
        # Contact sent this message to me (1-on-1, CC, multi-recipient, or @all)!
        if sender_pk:
            seen_me.add(sender_pk)
            base_s, _ = parse_recipient_address(msg.from_agent)
            with_me.append((sender_pk, _display_for_addr(msg.from_agent), base_s))
        return with_me, other_only

    # Message between other teammates (neither sender nor recipient is me)
    for addr in [msg.from_agent, *msg.to, *msg.cc]:
        if _addr_is_mine(addr, my_ids_lower, my_accounts_lower):
            continue
        pk = person_key_for(addr)
        if pk and pk not in seen_other:
            seen_other.add(pk)
            base_a, _ = parse_recipient_address(addr)
            other_only.append((pk, _display_for_addr(addr), base_a))
    return with_me, other_only


def list_chat_contacts(
    store: MailStore,
    current_identity: str,
    *,
    my_identities: Optional[Sequence[str]] = None,
    roster_peers: Sequence[str] = (),
    auto_read_replied: bool = True,
    mode: str = "direct",
) -> List[Dict[str, Any]]:
    """List people-first contacts (``mode='direct'``) or ``@all``/temp groups (``mode='groups'``)."""
    clean_mode = (mode or "direct").strip().lower()
    if clean_mode not in ("direct", "groups"):
        clean_mode = "direct"

    identities_list = list(dict.fromkeys([current_identity, *(my_identities or [])]))
    my_ids_lower, my_accounts_lower = _my_scope(current_identity, identities_list)
    index = SearchIndex(store)
    all_msgs, previews = index.list_lightweight_with_previews()
    reply_lookup = _build_reply_lookup(all_msgs)
    read_ids, acked_ids, archived_ids = store._load_merged_cursor(current_identity)
    unread_overrides = store._load_unread_overrides(current_identity)
    agent_plans = store._plan_ids_for_agent(current_identity)

    if clean_mode == "groups":
        return _list_group_rooms(
            all_msgs=all_msgs,
            previews=previews,
            current_identity=current_identity,
            identities_list=identities_list,
            my_ids_lower=my_ids_lower,
            my_accounts_lower=my_accounts_lower,
            read_ids=read_ids,
            acked_ids=acked_ids,
            archived_ids=archived_ids,
            unread_overrides=unread_overrides,
            reply_lookup=reply_lookup,
            auto_read_replied=auto_read_replied,
        )

    # People-first contact list: ONLY real people (zero A <-> B pair clutter!)
    buckets: Dict[str, Dict[str, Any]] = {}

    def _ensure_person(pk: str, display: str) -> Dict[str, Any]:
        b = buckets.get(pk)
        if b is None:
            b = {
                "person_key": pk,
                "display_name": display,
                "kind": "direct",
                "involves_me": False,
                "pinned": False,
                "broadcast_tags": [],
                "thread_id": "",
                "agents_order": [],
                "agents_seen": set(),
                "unread_count": 0,
                "message_count": 0,  # messages between this contact and me
                "other_count": 0,    # messages between this contact and other teammates
                "last_message_at": "",
                "last_message_id": "",
                "last_preview": "",
                "last_sender": "",
                "last_subject": "",
                "any_last_at": "",
                "any_last_id": "",
                "any_last_preview": "",
                "any_last_sender": "",
                "topics": [],
                "topics_seen": set(),
            }
            buckets[pk] = b
        return b

    def _add_agent(b: Dict[str, Any], addr: str) -> None:
        if is_broadcast_target(addr) or _is_person_broadcast(addr):
            return
        base, _ = parse_recipient_address(addr)
        clean = (base or "").strip()
        if clean and clean not in b["agents_seen"]:
            b["agents_seen"].add(clean)
            b["agents_order"].append(clean)

    for m in all_msgs:
        if m.id in archived_ids or _is_directory_message(m):
            continue
        is_read, *_ = _message_read_state(
            m,
            current_identity,
            identities_list,
            read_ids,
            acked_ids,
            archived_ids,
            unread_overrides,
            reply_lookup,
            auto_read_replied=auto_read_replied,
        )
        from_mine = _addr_is_mine(m.from_agent, my_ids_lower, my_accounts_lower)
        subj = _clean_subject(m.subject)
        with_me, other_only = _contact_relation_for_message(
            m, current_identity, my_ids_lower, my_accounts_lower, agent_plans
        )

        for pk, disp, agent_addr in with_me:
            b = _ensure_person(pk, disp)
            b["involves_me"] = True
            _add_agent(b, agent_addr)
            b["message_count"] += 1
            if not from_mine and not is_read:
                b["unread_count"] += 1
            if subj not in b["topics_seen"] and len(b["topics"]) < 4:
                b["topics_seen"].add(subj)
                b["topics"].append(subj)
            if not b["last_message_at"]:
                b["last_message_at"] = m.created_at
                b["last_message_id"] = m.id
                b["last_preview"] = previews.get(m.id, "")[:120]
                b["last_sender"] = m.from_agent
                b["last_subject"] = subj

        for pk, disp, agent_addr in other_only:
            b = _ensure_person(pk, disp)
            _add_agent(b, agent_addr)
            b["other_count"] += 1
            if not b["any_last_at"]:
                b["any_last_at"] = m.created_at
                b["any_last_id"] = m.id
                b["any_last_preview"] = previews.get(m.id, "")[:120]
                b["any_last_sender"] = m.from_agent

    # Seed known peers/roster contacts so all teammates & sub-agents appear
    for peer_addr in roster_peers:
        if is_broadcast_target(peer_addr) or _is_person_broadcast(peer_addr):
            continue
        if _addr_is_mine(peer_addr, my_ids_lower, my_accounts_lower):
            continue
        pk = person_key_for(peer_addr)
        if not pk:
            continue
        b = _ensure_person(pk, _display_for_addr(peer_addr))
        _add_agent(b, peer_addr)

    contacts: List[Dict[str, Any]] = []
    for b in buckets.values():
        agents = list(b["agents_order"])
        has_direct = bool(b["last_message_at"])
        contacts.append(
            {
                "person_key": b["person_key"],
                "display_name": b["display_name"],
                "kind": "direct",
                "involves_me": b["involves_me"],
                "pinned": False,
                "broadcast_tags": [],
                "thread_id": "",
                "agents": agents,
                "participant_count": 2,
                "default_target": agents[0] if agents else b["display_name"],
                "unread_count": b["unread_count"],
                "message_count": b["message_count"],
                "other_count": b["other_count"],
                "total_all_count": b["message_count"] + b["other_count"],
                "last_message_at": b["last_message_at"] or b["any_last_at"],
                "last_message_id": b["last_message_id"] or b["any_last_id"],
                "last_preview": b["last_preview"] if has_direct else (
                    f"[他人往来] {b['any_last_preview']}" if b["any_last_preview"] else ""
                ),
                "last_sender": b["last_sender"] if has_direct else b["any_last_sender"],
                "last_subject": b["last_subject"],
                "topics": b["topics"],
            }
        )

    contacts.sort(
        key=lambda c: (
            1 if c["message_count"] > 0 else 0,
            c["last_message_at"],
            c["last_message_id"],
        ),
        reverse=True,
    )
    return contacts


def _list_group_rooms(
    *,
    all_msgs: Sequence[Message],
    previews: Dict[str, str],
    current_identity: str,
    identities_list: Sequence[str],
    my_ids_lower: Set[str],
    my_accounts_lower: Set[str],
    read_ids: Set[str],
    acked_ids: Set[str],
    archived_ids: Set[str],
    unread_overrides: Set[str],
    reply_lookup: Any,
    auto_read_replied: bool,
) -> List[Dict[str, Any]]:
    group_threads = _analyze_group_threads(all_msgs, archived_ids, my_ids_lower, my_accounts_lower)
    is_team = "@" in current_identity

    buckets: Dict[str, Dict[str, Any]] = {}

    def _ensure_group(
        rkey: str,
        *,
        display: str,
        kind: str,
        broadcast_tags: Sequence[str] = (),
        thread_id: str = "",
        pinned: bool = False,
    ) -> Dict[str, Any]:
        b = buckets.get(rkey)
        if b is None:
            b = {
                "person_key": rkey,
                "display_name": display,
                "kind": kind,
                "involves_me": True,
                "pinned": pinned,
                "broadcast_tags": list(broadcast_tags),
                "thread_id": thread_id,
                "agents_order": [],
                "agents_seen": set(),
                "people_seen": set(),
                "unread_count": 0,
                "message_count": 0,
                "other_count": 0,
                "total_all_count": 0,
                "last_message_at": "",
                "last_message_id": "",
                "last_preview": "",
                "last_sender": "",
                "last_subject": "",
                "topics": [],
                "topics_seen": set(),
            }
            buckets[rkey] = b
        return b

    def _add_member(b: Dict[str, Any], addr: str) -> None:
        if is_broadcast_target(addr) or _is_person_broadcast(addr):
            return
        base, _ = parse_recipient_address(addr)
        clean = (base or "").strip()
        if clean and clean not in b["agents_seen"]:
            b["agents_seen"].add(clean)
            b["agents_order"].append(clean)
        pk = person_key_for(addr)
        if pk:
            b["people_seen"].add(pk)

    b_all = _ensure_group(
        "group:all",
        display="@all 全员广播群",
        kind="broadcast_channel",
        broadcast_tags=["all@all", "human@all"] if is_team else ["all"],
        pinned=True,
    )

    for m in all_msgs:
        if m.id in archived_ids or _is_directory_message(m):
            continue
        tid = m.thread_id or m.id
        gmeta = group_threads.get(tid)
        if not gmeta:
            continue
        is_read, *_ = _message_read_state(
            m,
            current_identity,
            identities_list,
            read_ids,
            acked_ids,
            archived_ids,
            unread_overrides,
            reply_lookup,
            auto_read_replied=auto_read_replied,
        )
        from_mine = _addr_is_mine(m.from_agent, my_ids_lower, my_accounts_lower)
        subj = _clean_subject(m.subject)

        if gmeta["is_broadcast"]:
            for addr in [m.from_agent, *m.to, *m.cc]:
                if not _addr_is_mine(addr, my_ids_lower, my_accounts_lower):
                    _add_member(b_all, addr)
            b_all["message_count"] += 1
            b_all["total_all_count"] += 1
            if not from_mine and not is_read:
                b_all["unread_count"] += 1
            if subj not in b_all["topics_seen"] and len(b_all["topics"]) < 4:
                b_all["topics_seen"].add(subj)
                b_all["topics"].append(subj)
            if not b_all["last_message_at"]:
                b_all["last_message_at"] = m.created_at
                b_all["last_message_id"] = m.id
                b_all["last_preview"] = previews.get(m.id, "")[:120]
                b_all["last_sender"] = m.from_agent
                b_all["last_subject"] = subj

        rkey = f"thread:{tid}"
        b = _ensure_group(
            rkey,
            display=gmeta["display_name"],
            kind="group_thread",
            broadcast_tags=gmeta["broadcast_tags"],
            thread_id=tid,
        )
        for addr in [m.from_agent, *m.to, *m.cc]:
            if not _addr_is_mine(addr, my_ids_lower, my_accounts_lower):
                _add_member(b, addr)
        b["message_count"] += 1
        b["total_all_count"] += 1
        if not from_mine and not is_read:
            b["unread_count"] += 1
        if not b["last_message_at"]:
            b["last_message_at"] = m.created_at
            b["last_message_id"] = m.id
            b["last_preview"] = previews.get(m.id, "")[:120]
            b["last_sender"] = m.from_agent
            b["last_subject"] = subj

    rooms: List[Dict[str, Any]] = []
    for b in buckets.values():
        agents = list(b["agents_order"])
        rooms.append(
            {
                "person_key": b["person_key"],
                "display_name": b["display_name"],
                "kind": b["kind"],
                "involves_me": True,
                "pinned": b["pinned"],
                "broadcast_tags": b["broadcast_tags"],
                "thread_id": b["thread_id"],
                "agents": agents,
                "participant_count": len(b["people_seen"]) + 1,
                "default_target": (
                    b["broadcast_tags"][0]
                    if b["broadcast_tags"]
                    else (agents[0] if agents else "all")
                ),
                "unread_count": b["unread_count"],
                "message_count": b["message_count"],
                "other_count": 0,
                "total_all_count": b["message_count"],
                "last_message_at": b["last_message_at"],
                "last_message_id": b["last_message_id"],
                "last_preview": b["last_preview"],
                "last_sender": b["last_sender"],
                "last_subject": b["last_subject"],
                "topics": b["topics"],
            }
        )

    rooms.sort(
        key=lambda c: (
            1 if c["pinned"] else 0,
            1 if c["last_message_at"] else 0,
            c["last_message_at"],
            c["last_message_id"],
        ),
        reverse=True,
    )
    return rooms


def get_chat_timeline(
    store: MailStore,
    current_identity: str,
    person_key: str,
    *,
    my_identities: Optional[Sequence[str]] = None,
    roster_peers: Sequence[str] = (),
    limit: int = 40,
    before_id: Optional[str] = None,
    mark_read: bool = False,
    auto_read_replied: bool = True,
    scope: str = "me",
) -> Dict[str, Any]:
    """Return chronological chat bubbles for a contact (``scope='me'|'all'``) or @all group room."""
    raw_key = (person_key or "").strip()
    target_key = raw_key if raw_key.startswith("thread:") else raw_key.lower()
    clean_scope = "all" if (scope or "").strip().lower() == "all" else "me"

    if not target_key:
        return {
            "person_key": "",
            "display_name": "",
            "kind": "direct",
            "scope": clean_scope,
            "involves_me": True,
            "broadcast_tags": [],
            "agents": [],
            "participants": [],
            "default_target": "",
            "messages": [],
            "total": 0,
            "with_me_count": 0,
            "other_count": 0,
            "has_more_older": False,
            "oldest_id": "",
            "unread_count": 0,
        }

    identities_list = list(dict.fromkeys([current_identity, *(my_identities or [])]))
    my_ids_lower, my_accounts_lower = _my_scope(current_identity, identities_list)
    index = SearchIndex(store)
    all_msgs, previews = index.list_lightweight_with_previews()
    reply_lookup = _build_reply_lookup(all_msgs)
    read_ids, acked_ids, archived_ids = store._load_merged_cursor(current_identity)
    unread_overrides = store._load_unread_overrides(current_identity)
    agent_plans = store._plan_ids_for_agent(current_identity)
    pending_ids = _load_pending_ids(store)

    is_team = "@" in current_identity
    is_group_all = target_key == "group:all"
    is_group_thread = target_key.startswith("thread:")
    group_threads = (
        _analyze_group_threads(all_msgs, archived_ids, my_ids_lower, my_accounts_lower)
        if (is_group_all or is_group_thread)
        else {}
    )

    kind = "broadcast_channel" if is_group_all else ("group_thread" if is_group_thread else "direct")
    display_name = target_key
    broadcast_tags: List[str] = []
    if is_group_all:
        display_name = "@all 全员广播群"
        broadcast_tags = ["all@all", "human@all", "agents@all"] if is_team else ["all"]
    elif is_group_thread:
        tid = target_key[7:]
        gmeta = group_threads.get(tid)
        if gmeta:
            display_name = gmeta["display_name"]
            broadcast_tags = list(gmeta["broadcast_tags"])

    matched_desc: List[Tuple[Message, str, bool]] = []  # (msg, side, is_other_peer_msg)
    agents_order: List[str] = []
    agents_seen: Set[str] = set()
    with_me_count = 0
    other_count = 0

    def _remember_agent(addr: str) -> None:
        nonlocal display_name
        if is_broadcast_target(addr) or _is_person_broadcast(addr):
            return
        base, _ = parse_recipient_address(addr)
        clean = (base or "").strip()
        if clean and clean not in agents_seen:
            agents_seen.add(clean)
            agents_order.append(clean)
            if kind == "direct":
                display_name = _display_for_addr(clean)

    for m in all_msgs:
        if m.id in archived_ids or _is_directory_message(m):
            continue
        from_mine = _addr_is_mine(m.from_agent, my_ids_lower, my_accounts_lower)

        if is_group_all:
            tid = m.thread_id or m.id
            gmeta = group_threads.get(tid)
            if not gmeta or not gmeta["is_broadcast"]:
                continue
            for addr in [m.from_agent, *m.to, *m.cc]:
                if not _addr_is_mine(addr, my_ids_lower, my_accounts_lower):
                    _remember_agent(addr)
            with_me_count += 1
            matched_desc.append((m, "me" if from_mine else "peer", False))
            continue

        if is_group_thread:
            tid = m.thread_id or m.id
            if tid != target_key[7:]:
                continue
            for addr in [m.from_agent, *m.to, *m.cc]:
                if not _addr_is_mine(addr, my_ids_lower, my_accounts_lower):
                    _remember_agent(addr)
            with_me_count += 1
            matched_desc.append((m, "me" if from_mine else "peer", False))
            continue

        # Direct contact window: organize all messages involving target_key!
        with_me_list, other_list = _contact_relation_for_message(
            m, current_identity, my_ids_lower, my_accounts_lower, agent_plans
        )
        matched_me = next((x for x in with_me_list if x[0] == target_key), None)
        if matched_me:
            _remember_agent(matched_me[2])
            with_me_count += 1
            matched_desc.append((m, "me" if from_mine else "peer", False))
            continue

        matched_other = next((x for x in other_list if x[0] == target_key), None)
        if matched_other:
            _remember_agent(matched_other[2])
            other_count += 1
            if clean_scope == "all":
                # Left if contact sent it, right if another teammate sent it to contact
                side = "peer" if person_key_for(m.from_agent) == target_key else "me"
                matched_desc.append((m, side, True))

    # Populate roster agents
    broadcast_choices: List[str] = []
    for peer_addr in roster_peers:
        if is_broadcast_target(peer_addr):
            if peer_addr not in broadcast_choices:
                broadcast_choices.append(peer_addr)
            continue
        if _addr_is_mine(peer_addr, my_ids_lower, my_accounts_lower):
            continue
        if kind == "direct" and person_key_for(peer_addr) == target_key:
            _remember_agent(peer_addr)

    if kind in ("broadcast_channel", "group_thread"):
        default_bcasts = (
            list(dict.fromkeys([*broadcast_tags, *broadcast_choices, "all@all", "human@all", "agents@all"]))
            if is_team
            else list(dict.fromkeys([*broadcast_tags, "all"]))
        )
        send_targets = list(dict.fromkeys([*default_bcasts, *agents_order]))
    else:
        send_targets = list(agents_order)

    # Auto-mark unread peer messages sent to me as read when opening the window
    if mark_read and matched_desc:
        unread_ids: List[str] = []
        for m, side, is_other_peer in matched_desc:
            if side != "peer" or is_other_peer:
                continue
            is_read, *_ = _message_read_state(
                m,
                current_identity,
                identities_list,
                read_ids,
                acked_ids,
                archived_ids,
                unread_overrides,
                reply_lookup,
                auto_read_replied=auto_read_replied,
            )
            if not is_read or m.id in unread_overrides:
                unread_ids.append(m.id)
        if unread_ids:
            store.mark_messages(current_identity, unread_ids, read=True, ack=False)
            read_ids, acked_ids, archived_ids = store._load_merged_cursor(current_identity)
            unread_overrides = store._load_unread_overrides(current_identity)

    total = len(matched_desc)
    start_idx = 0
    if before_id:
        for idx, (m, _side, _oth) in enumerate(matched_desc):
            if m.id == before_id:
                start_idx = idx + 1
                break

    page_desc = (
        matched_desc[start_idx : start_idx + limit] if limit > 0 else matched_desc[start_idx:]
    )
    has_more_older = bool(limit > 0 and (start_idx + len(page_desc)) < total)
    page_chrono = list(reversed(page_desc))
    bodies = index.fetch_bodies([m.id for m, _s, _o in page_chrono])

    unread_remaining = 0
    for m, side, is_other_peer in matched_desc:
        if side == "peer" and not is_other_peer:
            is_r, *_ = _message_read_state(
                m,
                current_identity,
                identities_list,
                read_ids,
                acked_ids,
                archived_ids,
                unread_overrides,
                reply_lookup,
                auto_read_replied=auto_read_replied,
            )
            if not is_r:
                unread_remaining += 1

    rendered: List[Dict[str, Any]] = []
    for m, side, is_other_peer in page_chrono:
        is_read, is_acked, is_archived, is_replied, needs_reply, replied_by_agent = (
            _message_read_state(
                m,
                current_identity,
                identities_list,
                read_ids,
                acked_ids,
                archived_ids,
                unread_overrides,
                reply_lookup,
                auto_read_replied=auto_read_replied,
            )
        )
        msg_bcasts = _broadcast_targets_in_msg(m)
        item = m.to_dict(include_body=False)
        item["body"] = bodies.get(m.id, "")
        item["body_preview"] = previews.get(m.id, "")
        item["side"] = side
        item["is_other_peer"] = is_other_peer
        item["is_broadcast"] = bool(msg_bcasts)
        item["broadcast_targets"] = msg_bcasts
        item["topic"] = _clean_subject(m.subject)
        item["is_read"] = is_read
        item["is_acked"] = is_acked
        item["is_archived"] = is_archived
        item["is_replied"] = is_replied
        item["replied_by_agent"] = replied_by_agent
        item["needs_reply"] = needs_reply
        item["pending"] = m.id in pending_ids
        rendered.append(item)

    oldest_id = rendered[0]["id"] if rendered else ""
    default_target = send_targets[0] if send_targets else display_name
    if kind == "group_thread" and not is_team and agents_order:
        default_target = broadcast_tags[0] if broadcast_tags else "all"

    return {
        "person_key": target_key,
        "display_name": display_name,
        "kind": kind,
        "scope": clean_scope,
        "involves_me": True,
        "broadcast_tags": broadcast_tags,
        "agents": send_targets,
        "participants": agents_order,
        "default_target": default_target,
        "messages": rendered,
        "total": total,
        "with_me_count": with_me_count,
        "other_count": other_count,
        "has_more_older": has_more_older,
        "oldest_id": oldest_id,
        "unread_count": unread_remaining,
    }
