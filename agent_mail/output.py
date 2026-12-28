from __future__ import annotations

import json
from typing import Any, Dict, FrozenSet, List

PRESERVE_BOOL_KEYS: FrozenSet[str] = frozenset(
    {
        "is_read",
        "is_acked",
        "is_replied",
        "needs_reply",
        "is_active",
        "ok",
        "created",
        "committed",
        "pulled",
        "pushed",
        "read",
        "ack",
        "archive",
        "unregistered",
        "joined_remote",
        "initialized",
    }
)

_DEFAULT_FALSE_STRIP_KEYS: FrozenSet[str] = frozenset(
    {
        "expects_reply",
        "is_archived",
        "is_expired",
    }
)


def prune_output(obj: Any) -> Any:
    """Recursively strip empty values and default non-status keys for compact output.

    Preserves root ``[]`` lists and never strips boolean status keys even when ``False``.
    """
    if isinstance(obj, list):
        return [prune_output(item) for item in obj]

    if isinstance(obj, dict):
        pruned: Dict[str, Any] = {}
        for key, value in obj.items():
            if value is None or value == "":
                continue
            if key == "priority" and value == "normal":
                continue
            if (
                key in _DEFAULT_FALSE_STRIP_KEYS
                and key not in PRESERVE_BOOL_KEYS
                and value is False
            ):
                continue

            if isinstance(value, dict):
                child = prune_output(value)
                if not child and key != "common":
                    continue
                pruned[key] = child
            elif isinstance(value, list):
                child_list = [prune_output(item) for item in value]
                if not child_list:
                    continue
                pruned[key] = child_list
            else:
                pruned[key] = value
        return pruned

    return obj


def dump_compact_json(obj: Any) -> str:
    """Serialize ``obj`` as pruned, single-line compact JSON."""
    return json.dumps(prune_output(obj), ensure_ascii=False, separators=(",", ":"))


def slim_send_receipt(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of a send/reply receipt dict without echoing the message body."""
    return {k: v for k, v in msg.items() if k != "body"}


def compact_receipt(msg: Dict[str, Any]) -> Dict[str, Any]:
    """An MCP send saves locally. Preserve routing and any partial ACK failure."""
    fields = ("id", "from", "to", "cc", "target_session", "reply_to",
              "acked_reply_to", "ack_error", "next")
    result = {key: msg[key] for key in fields if key in msg}
    if msg["thread_id"] != msg["id"]:
        result["thread_id"] = msg["thread_id"]
    result["delivery"] = "local"
    return result


def compact_read(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Retain all non-default metadata and the full body, including signed refs."""
    result = dict(msg)
    if result["thread_id"] == result["id"]:
        del result["thread_id"]
    if result["type"] == "note":
        del result["type"]
    if "is_read" in result:
        flags = ("is_read", "is_acked", "is_archived", "is_replied", "needs_reply")
        active = [key.removeprefix("is_") for key in flags if result.pop(key)]
        result["status"] = " ".join(active) or "unread"
    return result


def compact_batch(messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Shared fields are exact matches. Never move IDs or bodies out of their rows."""
    rows = [compact_read(msg) for msg in messages]
    common = {
        key: value for key, value in rows[0].items()
        if key not in ("id", "body") and all(key in row and row[key] == value for row in rows[1:])
    }
    return {
        "common": common,
        "messages": [{key: value for key, value in row.items() if key not in common} for row in rows],
    }


def slim_session_accept(result: Dict[str, Any]) -> Dict[str, Any]:
    """Omit duplicated ``offer.msg_summary`` when full ``message`` is already present."""
    if result.get("message") and isinstance(result.get("offer"), dict):
        out = dict(result)
        offer = dict(result["offer"])
        offer.pop("msg_summary", None)
        out["offer"] = offer
        return out
    return result
