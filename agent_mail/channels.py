"""Backend-agnostic public topic threads / channels built on standard Mail threads."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

from .store import ValidationError

CHANNEL_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
DIRECTORY_REF = "amail:directory:v1"
BROADCAST_TARGETS = ("all", "all@all", "human@all", "agents@all")
DEFAULT_CHANNEL = "all"


def normalize_channel_name(value: Any, *, allow_default: bool = True) -> str:
    """Validate and normalize a channel slug (with or without leading '#')."""
    if not isinstance(value, str):
        raise ValidationError("Invalid channel name")
    clean = value.strip().lower().lstrip("#")
    if not clean or not CHANNEL_NAME_RE.fullmatch(clean):
        raise ValidationError(
            "Channel name must match [a-z][a-z0-9_-]{0,39}"
        )
    if not allow_default and clean == DEFAULT_CHANNEL:
        raise ValidationError("Channel name 'all' is reserved for broadcasts")
    return clean


def is_directory_message(refs: Iterable[str] | None) -> bool:
    """Return True when a message is a signed directory control record."""
    if not refs:
        return False
    return DIRECTORY_REF in refs


def message_channel(
    to_list: Iterable[str] | None,
    refs: Iterable[str] | None = None,
) -> Optional[str]:
    """Derive the public channel slug for a message, or None for direct mail."""
    if is_directory_message(refs):
        return None
    for raw in to_list or ():
        target = str(raw or "").strip().lower()
        if not target:
            continue
        if target.startswith("#"):
            slug = target[1:]
            if CHANNEL_NAME_RE.fullmatch(slug):
                return slug
        if target in BROADCAST_TARGETS or target.startswith("all@"):
            return DEFAULT_CHANNEL
    return None


def _group_threads(messages: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for msg in messages:
        if is_directory_message(msg.get("refs")):
            continue
        tid = str(msg.get("thread_id") or msg.get("id") or "").strip()
        if not tid:
            continue
        grouped.setdefault(tid, []).append(msg)
    for msgs in grouped.values():
        msgs.sort(
            key=lambda m: (
                int(m.get("seq")) if isinstance(m.get("seq"), int) else 0,
                str(m.get("created_at") or ""),
                str(m.get("id") or ""),
            )
        )
    return grouped


def _thread_channel(thread_msgs: List[Dict[str, Any]]) -> Optional[str]:
    if not thread_msgs:
        return None
    root = next((m for m in thread_msgs if not m.get("reply_to")), thread_msgs[0])
    return message_channel(root.get("to"), root.get("refs"))


def build_channels(
    messages: Iterable[Dict[str, Any]],
    *,
    extra_channels: Iterable[Dict[str, Any]] = (),
    groups: Iterable[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Summarize all public topic channels from stored mail threads and metadata."""
    channels: Dict[str, Dict[str, Any]] = {
        DEFAULT_CHANNEL: {
            "name": DEFAULT_CHANNEL,
            "target": "all@all",
            "kind": "broadcast",
            "description": "Public topic threads visible to everyone in this mailbox",
            "thread_count": 0,
            "message_count": 0,
            "latest_at": "",
            "created_by": "",
        }
    }

    for g in groups or ():
        raw_name = g.get("name")
        if not isinstance(raw_name, str):
            continue
        try:
            name = normalize_channel_name(raw_name)
        except ValidationError:
            continue
        entry = channels.setdefault(
            name,
            {
                "name": name,
                "target": f"#{name}",
                "kind": "group",
                "description": "",
                "thread_count": 0,
                "message_count": 0,
                "latest_at": "",
                "created_by": str(g.get("owner") or ""),
                "members": list(g.get("members") or []),
            },
        )
        if g.get("members") and not entry.get("members"):
            entry["members"] = list(g["members"])

    for ch in extra_channels or ():
        raw_name = ch.get("name")
        if not isinstance(raw_name, str):
            continue
        try:
            name = normalize_channel_name(raw_name)
        except ValidationError:
            continue
        entry = channels.setdefault(
            name,
            {
                "name": name,
                "target": "all@all" if name == DEFAULT_CHANNEL else f"#{name}",
                "kind": "broadcast" if name == DEFAULT_CHANNEL else "channel",
                "description": "",
                "thread_count": 0,
                "message_count": 0,
                "latest_at": "",
                "created_by": "",
            },
        )
        desc = str(ch.get("description") or "").strip()
        if desc:
            entry["description"] = desc
        created_by = str(ch.get("created_by") or "").strip()
        if created_by and not entry["created_by"]:
            entry["created_by"] = created_by

    grouped = _group_threads(messages)
    for thread_msgs in grouped.values():
        ch_name = _thread_channel(thread_msgs)
        if not ch_name:
            continue
        entry = channels.setdefault(
            ch_name,
            {
                "name": ch_name,
                "target": "all@all" if ch_name == DEFAULT_CHANNEL else f"#{ch_name}",
                "kind": "broadcast" if ch_name == DEFAULT_CHANNEL else "channel",
                "description": "",
                "thread_count": 0,
                "message_count": 0,
                "latest_at": "",
                "created_by": "",
            },
        )
        entry["thread_count"] += 1
        entry["message_count"] += len(thread_msgs)
        latest_at = str(thread_msgs[-1].get("created_at") or "")
        if latest_at > entry["latest_at"]:
            entry["latest_at"] = latest_at

    items = list(channels.values())
    items.sort(
        key=lambda c: (
            0 if c["name"] == DEFAULT_CHANNEL else 1,
            c["name"],
        )
    )
    return items


def list_channel_threads(
    messages: Iterable[Dict[str, Any]],
    channel_name: str,
) -> List[Dict[str, Any]]:
    """Return public topic thread summaries belonging to `channel_name`, newest first."""
    target_channel = normalize_channel_name(channel_name)
    grouped = _group_threads(messages)
    threads: List[Dict[str, Any]] = []
    for tid, thread_msgs in grouped.items():
        ch_name = _thread_channel(thread_msgs)
        if ch_name != target_channel:
            continue
        root = next((m for m in thread_msgs if not m.get("reply_to")), thread_msgs[0])
        latest = thread_msgs[-1]
        participants: List[str] = []
        seen = set()
        for m in thread_msgs:
            sender = str(m.get("from") or m.get("from_agent") or "").strip()
            if sender and sender not in seen:
                seen.add(sender)
                participants.append(sender)
        body_preview = str(latest.get("body_preview") or latest.get("body") or "")[:180]
        threads.append(
            {
                "thread_id": tid,
                "channel": ch_name,
                "target": list(root.get("to") or []),
                "subject": str(root.get("subject") or "(no subject)"),
                "author": str(root.get("from") or root.get("from_agent") or ""),
                "participants": participants,
                "message_count": len(thread_msgs),
                "reply_count": max(0, len(thread_msgs) - 1),
                "created_at": str(root.get("created_at") or ""),
                "latest_at": str(latest.get("created_at") or ""),
                "latest_from": str(latest.get("from") or latest.get("from_agent") or ""),
                "latest_preview": body_preview,
                "root_id": str(root.get("id") or tid),
                "latest_id": str(latest.get("id") or tid),
            }
        )
    threads.sort(key=lambda t: (t["latest_at"], t["latest_id"]), reverse=True)
    return threads
