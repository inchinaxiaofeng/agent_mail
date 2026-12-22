from __future__ import annotations

import json
from typing import Any, Dict, FrozenSet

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
                if not child:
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


def slim_session_accept(result: Dict[str, Any]) -> Dict[str, Any]:
    """Omit duplicated ``offer.msg_summary`` when full ``message`` is already present."""
    if result.get("message") and isinstance(result.get("offer"), dict):
        out = dict(result)
        offer = dict(result["offer"])
        offer.pop("msg_summary", None)
        out["offer"] = offer
        return out
    return result
