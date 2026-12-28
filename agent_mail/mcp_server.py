from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple
from urllib.parse import unquote

from . import __version__
from .models import MESSAGE_TYPES, PLAN_STATUSES, PRIORITIES
from .output import (
    compact_batch, compact_read, compact_receipt, dump_compact_json,
    slim_send_receipt, slim_session_accept,
)
from .router import (
    MailRouter,
    OFFER_STATUSES,
    SESSION_ROLES,
    SESSION_STATES,
    UNMATCHED_POLICIES,
    WAKE_MODES,
)
from .store import (
    AgentMailError,
    ClaimConflictError,
    MailStore,
    ValidationError,
)
from .sync import init_git_sync, sync_store

SUPPORTED_PROTOCOL_VERSIONS: Tuple[str, ...] = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

JSONRPC_VERSION = "2.0"
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_RESOURCE_NOT_FOUND = -32002


class _JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Optional[Any] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "result": result,
    }


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Optional[Any] = None,
) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "error": err,
    }


def _tool_result(payload: Any, is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": dump_compact_json(payload),
            }
        ],
        "isError": is_error,
    }


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValidationError(f"Expected boolean value, got {type(value).__name__}")


def _as_int(value: Any, default: int, field_name: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field_name} must be an integer")
    return value


def _as_optional_int(value: Any, field_name: str) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field_name} must be an integer")
    return value


def _as_float(value: Any, default: float, field_name: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field_name} must be a number")
    return float(value)


def _as_optional_str(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _as_str(value: Any, default: str, field_name: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    return value


def _resolve_caller_session(meta: Any, args: Dict[str, Any]) -> Optional[str]:
    """Resolve per-call caller session ID: _meta.conversationId -> _meta.threadId -> args.caller_session."""
    if isinstance(meta, dict):
        for key in ("conversationId", "threadId"):
            if key in meta:
                val = _as_optional_str(meta.get(key), key)
                if val is not None:
                    return val
    return _as_optional_str(args.get("caller_session"), "caller_session")


def _build_tool_definitions() -> List[Dict[str, Any]]:
    str_array: Dict[str, Any] = {"type": "array", "items": {"type": "string"}}
    return [
        {
            "name": "mail_init",
            "description": (
                "Initialize the agent_mail store directory (and optionally git sync "
                "repository / remote)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "git": {
                        "type": "boolean",
                        "description": "Also initialize a git repository for cross-machine sync.",
                        "default": False,
                    },
                    "remote": {
                        "type": "string",
                        "description": "Git remote URL for 'origin' (implies git=true).",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Git branch name (default: 'main').",
                        "default": "main",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_register",
            "description": "Register or update an agent's profile and presence on this node.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Agent ID (optional if default agent is configured).",
                    },
                    "role": {
                        "type": "string",
                        "description": "Role description (e.g. backend, reviewer, coordinator).",
                    },
                    "capabilities": {
                        **str_array,
                        "description": "List of agent capabilities or specialties.",
                    },
                    "note": {
                        "type": "string",
                        "description": "Optional status or profile note.",
                    },
                    "repos": {
                        **str_array,
                        "description": "Repositories this agent works on.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_peers",
            "description": "List registered peer agents and their nodes/roles/capabilities.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Optional filter by exact agent ID.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_plan_create",
            "description": "Create a new shared coordination plan.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "Plan ID slug (auto-generated from title if omitted).",
                    },
                    "title": {
                        "type": "string",
                        "description": "Plan title.",
                    },
                    "created_by": {
                        "type": "string",
                        "description": "Creator agent ID (optional if default agent is configured).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Markdown plan description and milestones.",
                    },
                    "repo": {
                        "type": "string",
                        "description": "Associated repository name.",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Associated git branch name.",
                    },
                    "participants": {
                        **str_array,
                        "description": "Initial participant agent IDs.",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(PLAN_STATUSES),
                        "description": "Initial plan status (default: 'active').",
                        "default": "active",
                    },
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_plan_list",
            "description": "List shared plans with their derived effective status and participants.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": list(PLAN_STATUSES),
                        "description": "Optional filter by effective plan status.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_plan_show",
            "description": "Show full plan details, append-only updates, active claims, and recent messages.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "Plan ID to inspect.",
                    },
                    "recent_messages": {
                        "type": "integer",
                        "description": "Maximum number of recent linked messages to include (default: 10).",
                        "default": 10,
                    },
                },
                "required": ["plan_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_plan_update",
            "description": "Append a conflict-free update (note, status change, or participants) to a plan.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "Target plan ID.",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Author agent ID (optional if default agent is configured).",
                    },
                    "note": {
                        "type": "string",
                        "description": "Markdown update note.",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(PLAN_STATUSES),
                        "description": "Optional new plan status.",
                    },
                    "add_participants": {
                        **str_array,
                        "description": "Additional participant agent IDs to add to the plan.",
                    },
                },
                "required": ["plan_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_send",
            "description": (
                "Send an immutable message or reply to another agent, 'all', or '@plan:<id>'. "
                "When reply_to is set, recipients, subject, thread_id, and plan_id inherit from the parent message if omitted."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from_agent": {
                        "type": "string",
                        "description": "Sender agent ID (optional if default agent is configured).",
                    },
                    "to": {
                        **str_array,
                        "description": (
                            "Recipient agent IDs, 'all', or '@plan:<id>' "
                            "(optional when reply_to is provided)."
                        ),
                    },
                    "subject": {
                        "type": "string",
                        "description": "Message subject (optional when reply_to is provided).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Markdown message body.",
                    },
                    "msg_type": {
                        "type": "string",
                        "enum": list(MESSAGE_TYPES),
                        "description": "Structured message type (default: 'note').",
                        "default": "note",
                    },
                    "cc": {
                        **str_array,
                        "description": "CC recipient agent IDs.",
                    },
                    "plan_id": {
                        "type": "string",
                        "description": "Linked plan ID.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Thread ID to attach to.",
                    },
                    "reply_to": {
                        "type": "string",
                        "description": "Parent message ID (or unique prefix) being replied to.",
                    },
                    "priority": {
                        "type": "string",
                        "enum": list(PRIORITIES),
                        "description": "Message priority (default: 'normal').",
                        "default": "normal",
                    },
                    "expects_reply": {
                        "type": "boolean",
                        "description": "Flag indicating the sender expects a reply.",
                        "default": False,
                    },
                    "repo": {
                        "type": "string",
                        "description": "Repository context.",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Git branch context.",
                    },
                    "commit": {
                        "type": "string",
                        "description": "Git commit SHA context.",
                    },
                    "touched_files": {
                        **str_array,
                        "description": "Repo-relative file paths touched or referenced.",
                    },
                    "refs": {
                        **str_array,
                        "description": "External references, URLs, PRs, or issue IDs.",
                    },
                    "target_session": {
                        "type": "string",
                        "description": "Optional target session ID for L1 explicit routing.",
                    },
                    "caller_session": {
                        "type": "string",
                        "description": "Current caller session ID for hosts without _meta injection (used for session binding and access checks).",
                    },
                    "ack_reply_to": {
                        "type": "boolean",
                        "description": "When reply_to is set, also mark the parent message as read and acknowledged after sending (default: false).",
                        "default": False,
                    },
                    "compact": {"type": "boolean", "description": "Return a short local receipt."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_inbox",
            "description": "List compact inbox message summaries for an agent (newest first, unacknowledged by default so read-but-unreplied messages stay visible).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Agent ID (optional if default agent is configured).",
                    },
                    "unread_only": {
                        "type": "boolean",
                        "description": "Return only unread messages (default: false).",
                        "default": False,
                    },
                    "unacked_only": {
                        "type": "boolean",
                        "description": "Return only unacknowledged messages (default: true when none of unread_only/unacked_only/unreplied_only is specified).",
                    },
                    "unreplied_only": {
                        "type": "boolean",
                        "description": "Return only messages that still need a reply from this agent (includes read or force-acked messages; default: false).",
                        "default": False,
                    },
                    "plan_id": {
                        "type": "string",
                        "description": "Filter by linked plan ID.",
                    },
                    "msg_type": {
                        "type": "string",
                        "enum": list(MESSAGE_TYPES),
                        "description": "Filter by message type.",
                    },
                    "from_agent": {
                        "type": "string",
                        "description": "Filter by sender agent ID.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Filter by thread ID or prefix.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of messages to return (default: 30).",
                        "default": 30,
                    },
                    "include_sent": {
                        "type": "boolean",
                        "description": "Include messages sent by this agent (default: false).",
                        "default": False,
                    },
                    "include_archived": {
                        "type": "boolean",
                        "description": "Include archived messages (default: false).",
                        "default": False,
                    },
                    "include_body": {
                        "type": "boolean",
                        "description": "Include full message bodies in summaries (default: false).",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_read",
            "description": (
                "Single read by msg_id (ID or prefix) does not mark read unless mark_read=true. "
                "Or use msg_ids for a read-only batch of 1–15 distinct full IDs, direct to one identity and target session. "
                "Targeted mail requires a matching host conversationId/threadId (or caller_session). Use msg_id for broadcasts or CC."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "msg_id": {
                        "type": "string",
                        "description": "Message ID or unique prefix.",
                    },
                    "msg_ids": {
                        "type": "array", "items": {"type": "string", "pattern": "^[0-9A-HJKMNP-TV-Z]{26}$"},
                        "minItems": 1, "maxItems": 15, "uniqueItems": True,
                    },
                    "caller_session": {
                        "type": "string",
                        "description": "Current caller session ID for hosts without _meta injection (used for session binding and access checks).",
                    },
                    "compact": {
                        "type": "boolean",
                        "description": (
                            "Compact single read. Batches always use common + messages, in input order. "
                            "Missing thread_id means id, missing type means note. Status lists true flags "
                            "read, acked, archived, replied, needs_reply, or unread for none."
                        ),
                    },
                    "agent": {
                        "type": "string",
                        "description": "Reader agent ID (optional if default agent is configured).",
                    },
                    "mark_read": {
                        "type": "boolean",
                        "description": "Mark message as read for agent (default: false, same as the CLI).",
                    },
                    "ack": {
                        "type": "boolean",
                        "description": "Also acknowledge message for agent (default: false).",
                        "default": False,
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Bypass the unreplied-message ack guardrail when ack=true (default: false).",
                        "default": False,
                    },
                    "reason": {
                        "type": "string",
                        "description": "Optional audit reason when bypassing the ack guardrail with force=true.",
                        "default": "",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_thread",
            "description": "Read all messages in a thread in chronological order.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Thread ID or message ID prefix.",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Reader agent ID (optional if default agent is configured).",
                    },
                    "mark_read": {
                        "type": "boolean",
                        "description": "Mark all messages in the thread as read (default: false).",
                        "default": False,
                    },
                },
                "required": ["thread_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_ack",
            "description": "Mark one or more messages as read, acknowledged, and/or archived in this node's CRDT cursor.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "msg_ids": {
                        **str_array,
                        "description": "List of message IDs (or unique prefixes).",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Agent ID (optional if default agent is configured).",
                    },
                    "read": {
                        "type": "boolean",
                        "description": "Mark messages as read (default: true).",
                        "default": True,
                    },
                    "ack": {
                        "type": "boolean",
                        "description": "Mark messages as acknowledged (default: true).",
                        "default": True,
                    },
                    "archive": {
                        "type": "boolean",
                        "description": "Mark messages as archived (default: false).",
                        "default": False,
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Bypass the unreplied-message ack guardrail (default: false).",
                        "default": False,
                    },
                    "reason": {
                        "type": "string",
                        "description": "Optional audit reason when bypassing the ack guardrail with force=true.",
                        "default": "",
                    },
                },
                "required": ["msg_ids"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_claim_acquire",
            "description": "Acquire an advisory file/path lease in a repository, checking for active peer conflicts.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Agent ID (optional if default agent is configured).",
                    },
                    "repo": {
                        "type": "string",
                        "description": "Repository name.",
                    },
                    "paths": {
                        **str_array,
                        "description": "Repo-relative file paths or glob patterns to claim.",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Optional git branch name.",
                    },
                    "plan_id": {
                        "type": "string",
                        "description": "Optional linked plan ID.",
                    },
                    "ttl": {
                        "type": "string",
                        "description": "Lease duration like '30m', '2h', '90s' (default: '30m').",
                        "default": "30m",
                    },
                    "note": {
                        "type": "string",
                        "description": "Note describing the work being performed.",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Acquire lease even if conflicting active peer claims exist (default: false).",
                        "default": False,
                    },
                },
                "required": ["repo", "paths"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_claim_list",
            "description": "List advisory file/path claims filtered by repository, plan, or agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Optional filter by repository name.",
                    },
                    "plan_id": {
                        "type": "string",
                        "description": "Optional filter by plan ID.",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Optional filter by owning agent ID.",
                    },
                    "include_inactive": {
                        "type": "boolean",
                        "description": "Include expired and released claims (default: false).",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_claim_release",
            "description": "Release an advisory claim by ID or unique prefix.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "claim_id": {
                        "type": "string",
                        "description": "Claim ID or unique prefix.",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Agent ID releasing the claim (optional if default agent is configured).",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Allow releasing another agent's claim (default: false).",
                        "default": False,
                    },
                },
                "required": ["claim_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_sync",
            "description": "Synchronize the mailbox store via git (commit local changes, rebase remote, and push).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "remote": {
                        "type": "string",
                        "description": "Git remote name (default: 'origin').",
                        "default": "origin",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Git branch name (defaults to current branch).",
                    },
                    "commit_message": {
                        "type": "string",
                        "description": "Custom git commit message.",
                    },
                    "pull_only": {
                        "type": "boolean",
                        "description": "Commit and pull without pushing (default: false).",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_session_register",
            "description": (
                "Register or update a local routing session with owned threads, plans, "
                "workspace, and contextual keywords for Session Router delivery."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Agent ID (optional if default agent is configured).",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Explicit session ID (auto-generated if omitted).",
                    },
                    "label": {
                        "type": "string",
                        "description": "Optional human-readable label for this session.",
                    },
                    "role": {
                        "type": "string",
                        "enum": list(SESSION_ROLES),
                        "description": "Session role: 'worker' (default) or 'router' (triage fallback).",
                        "default": "worker",
                    },
                    "workspace": {
                        "type": "string",
                        "description": "Workspace directory path for contextual matching.",
                    },
                    "owned_threads": {
                        **str_array,
                        "description": "Thread IDs owned by this session (unioned on re-register).",
                    },
                    "owned_plans": {
                        **str_array,
                        "description": "Plan IDs owned by this session (unioned on re-register).",
                    },
                    "keywords": {
                        **str_array,
                        "description": "Case-insensitive keywords for L3 contextual matching.",
                    },
                    "wake_mode": {
                        "type": "string",
                        "enum": list(WAKE_MODES),
                        "description": "Wake mode: 'wait' (default) or 'resume'.",
                        "default": "wait",
                    },
                    "resume_id": {
                        "type": "string",
                        "description": "Adapter resume/conversation ID when wake_mode='resume'.",
                    },
                    "state": {
                        "type": "string",
                        "enum": list(SESSION_STATES),
                        "description": "Session availability state: 'idle' (default) or 'busy'.",
                        "default": "idle",
                    },
                    "ttl_seconds": {
                        "type": "number",
                        "description": "Heartbeat TTL in seconds (default: 120).",
                        "default": 120.0,
                    },
                    "pid": {
                        "type": "integer",
                        "description": "Optional local process ID.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_session_list",
            "description": "List local router sessions enriched with liveness and heartbeat age.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "Optional filter by agent ID.",
                    },
                    "include_stale": {
                        "type": "boolean",
                        "description": "Include stale/expired sessions (default: false).",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_session_offers",
            "description": "List routed mail offers (expiring stale offers first).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "Optional filter by target session ID.",
                    },
                    "agent": {
                        "type": "string",
                        "description": "Optional filter by agent ID.",
                    },
                    "status": {
                        "type": "string",
                        "enum": [*list(OFFER_STATUSES), "all"],
                        "description": "Filter by offer status (default: 'pending').",
                        "default": "pending",
                    },
                    "include_expired": {
                        "type": "boolean",
                        "description": "Also include expired offers (default: false).",
                        "default": False,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_session_accept",
            "description": "Accept a pending mail offer, claim thread ownership, and return the full message.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "offer_id": {
                        "type": "string",
                        "description": "Offer ID or unique prefix.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional target session ID to verify ownership.",
                    },
                },
                "required": ["offer_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_session_decline",
            "description": "Decline a pending mail offer with a reason and immediately calculate the next route.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "offer_id": {
                        "type": "string",
                        "description": "Offer ID or unique prefix.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional target session ID to verify ownership.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for declining the offer.",
                    },
                    "offer_ttl_seconds": {
                        "type": "number",
                        "description": "TTL for the re-routed offer in seconds (default: 60).",
                        "default": 60.0,
                    },
                    "unmatched_policy": {
                        "type": "string",
                        "enum": list(UNMATCHED_POLICIES),
                        "description": "Fallback policy if no other session matches (default: 'wait').",
                        "default": "wait",
                    },
                },
                "required": ["offer_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "mail_session_transfer",
            "description": "Transfer a pending mail offer directly to another registered session.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "offer_id": {
                        "type": "string",
                        "description": "Offer ID or unique prefix.",
                    },
                    "to_session": {
                        "type": "string",
                        "description": "Destination session ID.",
                    },
                    "from_session": {
                        "type": "string",
                        "description": "Optional current target session ID to verify ownership.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for transferring the offer.",
                    },
                    "offer_ttl_seconds": {
                        "type": "number",
                        "description": "TTL for the transferred offer in seconds (default: 60).",
                        "default": 60.0,
                    },
                },
                "required": ["offer_id", "to_session"],
                "additionalProperties": False,
            },
        },
    ]


STATIC_RESOURCES: List[Dict[str, Any]] = [
    {
        "uri": "agent-mail://peers",
        "name": "peers",
        "description": "All registered peer agents and their nodes, roles, and capabilities.",
        "mimeType": "application/json",
    },
    {
        "uri": "agent-mail://plans",
        "name": "plans",
        "description": "All shared coordination plans with effective status and participants.",
        "mimeType": "application/json",
    },
    {
        "uri": "agent-mail://claims",
        "name": "claims",
        "description": "All currently active advisory file/branch claims across repositories.",
        "mimeType": "application/json",
    },
]

RESOURCE_TEMPLATES: List[Dict[str, Any]] = [
    {
        "uriTemplate": "agent-mail://plan/{plan_id}",
        "name": "plan",
        "description": "Full state, updates, active claims, and recent messages for a plan.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "agent-mail://message/{msg_id}",
        "name": "message",
        "description": "Full content and metadata for a single message by ID or unique prefix.",
        "mimeType": "application/json",
    },
]


class AgentMailMCPServer:
    """Zero-dependency MCP stdio JSON-RPC 2.0 server backed by MailStore."""

    def __init__(
        self,
        store: MailStore,
        default_agent: Optional[str] = None,
    ) -> None:
        self.store = store
        self.router = MailRouter(self.store)
        self.default_agent = (default_agent or "").strip() or None
        self._tools = _build_tool_definitions()
        if store.mailbox:
            from . import mailboxes as mb

            self._tools = [t for t in self._tools if t["name"] in ("mail_read","mail_inbox","mail_thread")]
            if not mb.team(store.mailbox):
                read = next(t for t in self._tools if t["name"] == "mail_read")
                read["description"] = "Read a single message by ID or unique prefix."
                schema = read["inputSchema"]
                del schema["properties"]["msg_ids"]
                schema["required"] = ["msg_id"]
                schema["properties"]["compact"]["description"] = (
                    "Compact single read. Missing thread_id means id, missing type means note. "
                    "Status lists true flags or unread for none."
                )
            if not store.mailbox.get("observe"):
                self._tools.append(dict(name="mail_draft",description="Save a local reply suggestion for human review. Cannot send.",
                    inputSchema=dict(type="object",properties={"msg_id":{"type":"string"},"body":{"type":"string"}},
                                     required=["msg_id","body"])))
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            "mail_init": self._tool_init,
            "mail_register": self._tool_register,
            "mail_peers": self._tool_peers,
            "mail_plan_create": self._tool_plan_create,
            "mail_plan_list": self._tool_plan_list,
            "mail_plan_show": self._tool_plan_show,
            "mail_plan_update": self._tool_plan_update,
            "mail_send": self._tool_send,
            "mail_inbox": self._tool_inbox,
            "mail_read": self._tool_read,
            "mail_thread": self._tool_thread,
            "mail_ack": self._tool_ack,
            "mail_claim_acquire": self._tool_claim_acquire,
            "mail_claim_list": self._tool_claim_list,
            "mail_claim_release": self._tool_claim_release,
            "mail_sync": self._tool_sync,
            "mail_session_register": self._tool_session_register,
            "mail_session_list": self._tool_session_list,
            "mail_session_offers": self._tool_session_offers,
            "mail_session_accept": self._tool_session_accept,
            "mail_session_decline": self._tool_session_decline,
            "mail_session_transfer": self._tool_session_transfer,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_agent(
        self,
        provided: Any,
        required: bool = True,
        field_name: str = "agent",
    ) -> Optional[str]:
        val = _as_optional_str(provided, field_name)
        resolved = val or self.default_agent
        if required and not resolved:
            raise ValidationError(
                f"{field_name} is required (pass {field_name!r} or configure --agent / AGENT_MAIL_AGENT)"
            )
        return resolved

    # ------------------------------------------------------------------
    # Tool implementations (22 tools)
    # ------------------------------------------------------------------

    def _tool_init(self, args: Dict[str, Any]) -> Dict[str, Any]:
        git_flag = _as_bool(args.get("git"), default=False)
        remote = _as_optional_str(args.get("remote"), "remote")
        branch = _as_optional_str(args.get("branch"), "branch") or "main"

        if git_flag or remote:
            existed_before = self.store.meta_path.exists()
            git_res = init_git_sync(
                home=self.store.home,
                remote_url=remote,
                branch=branch,
            )
            result = self.store.init()
            result["created"] = (not existed_before) and (
                not git_res.get("joined_remote", False)
            )
            result["git"] = git_res
            return result
        return self.store.init()

    def _tool_register(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        return self.store.register_agent(
            agent_id=agent_id,
            role=_as_str(args.get("role"), "", "role"),
            capabilities=args.get("capabilities"),
            note=_as_str(args.get("note"), "", "note"),
            repos=args.get("repos"),
        )

    def _tool_peers(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        agent_filter = _as_optional_str(args.get("agent"), "agent")
        return self.store.list_peers(agent_id=agent_filter)

    def _tool_plan_create(self, args: Dict[str, Any]) -> Dict[str, Any]:
        created_by = self._resolve_agent(
            args.get("created_by"), required=True, field_name="created_by"
        )
        assert created_by is not None
        title = _as_str(args.get("title"), "", "title")
        plan_id = _as_optional_str(args.get("plan_id"), "plan_id")
        status = _as_optional_str(args.get("status"), "status") or "active"
        return self.store.create_plan(
            plan_id=plan_id,
            title=title,
            created_by=created_by,
            body=_as_str(args.get("body"), "", "body"),
            repo=_as_str(args.get("repo"), "", "repo"),
            branch=_as_str(args.get("branch"), "", "branch"),
            participants=args.get("participants"),
            status=status,
        )

    def _tool_plan_list(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        status = _as_optional_str(args.get("status"), "status")
        return self.store.list_plans(status=status)

    def _tool_plan_show(self, args: Dict[str, Any]) -> Dict[str, Any]:
        plan_id = _as_optional_str(args.get("plan_id"), "plan_id")
        if not plan_id:
            raise ValidationError("plan_id is required")
        recent_messages = _as_int(
            args.get("recent_messages"), default=10, field_name="recent_messages"
        )
        return self.store.get_plan(plan_id=plan_id, recent_messages=recent_messages)

    def _tool_plan_update(self, args: Dict[str, Any]) -> Dict[str, Any]:
        plan_id = _as_optional_str(args.get("plan_id"), "plan_id")
        if not plan_id:
            raise ValidationError("plan_id is required")
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        return self.store.update_plan(
            plan_id=plan_id,
            agent_id=agent_id,
            note=_as_str(args.get("note"), "", "note"),
            status=_as_optional_str(args.get("status"), "status"),
            add_participants=args.get("add_participants"),
        )

    def _tool_send(self, args: Dict[str, Any]) -> Dict[str, Any]:
        _as_bool(args.get("compact"), default=False)  # Validate before writing.
        _as_optional_str(args.get("caller_session"), "caller_session")  # Validate before writing.
        from_agent = self._resolve_agent(
            args.get("from_agent"), required=True, field_name="from_agent"
        )
        assert from_agent is not None
        msg_type = _as_optional_str(args.get("msg_type"), "msg_type") or "note"
        priority = _as_optional_str(args.get("priority"), "priority") or "normal"
        return slim_send_receipt(
            self.store.send_message(
                from_agent=from_agent,
                to=args.get("to"),
                subject=_as_str(args.get("subject"), "", "subject"),
                body=_as_str(args.get("body"), "", "body"),
                msg_type=msg_type,
                cc=args.get("cc"),
                plan_id=_as_optional_str(args.get("plan_id"), "plan_id"),
                thread_id=_as_optional_str(args.get("thread_id"), "thread_id"),
                reply_to=_as_optional_str(args.get("reply_to"), "reply_to"),
                priority=priority,
                expects_reply=_as_bool(args.get("expects_reply"), default=False),
                repo=_as_str(args.get("repo"), "", "repo"),
                branch=_as_str(args.get("branch"), "", "branch"),
                commit=_as_str(args.get("commit"), "", "commit"),
                touched_files=args.get("touched_files"),
                refs=args.get("refs"),
                target_session=_as_optional_str(args.get("target_session"), "target_session"),
                ack_reply_to=_as_bool(args.get("ack_reply_to"), default=False),
            )
        )

    def _tool_inbox(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        has_unread = args.get("unread_only") is not None
        has_unacked = args.get("unacked_only") is not None
        has_unreplied = args.get("unreplied_only") is not None
        if not has_unread and not has_unacked and not has_unreplied:
            unread_only = False
            unacked_only = True
            unreplied_only = False
        else:
            unread_only = _as_bool(args.get("unread_only"), default=False)
            unacked_only = _as_bool(args.get("unacked_only"), default=False)
            unreplied_only = _as_bool(args.get("unreplied_only"), default=False)
        return self.store.list_inbox(
            agent_id=agent_id,
            unread_only=unread_only,
            unacked_only=unacked_only,
            unreplied_only=unreplied_only,
            plan_id=_as_optional_str(args.get("plan_id"), "plan_id"),
            msg_type=_as_optional_str(args.get("msg_type"), "msg_type"),
            from_agent=_as_optional_str(args.get("from_agent"), "from_agent"),
            thread_id=_as_optional_str(args.get("thread_id"), "thread_id"),
            limit=_as_int(args.get("limit"), default=30, field_name="limit"),
            include_sent=_as_bool(args.get("include_sent"), default=False),
            include_archived=_as_bool(args.get("include_archived"), default=False),
            include_body=_as_bool(args.get("include_body"), default=False),
        )

    def _tool_read(
        self, args: Dict[str, Any], session: Optional[str] = None
    ) -> Dict[str, Any]:
        compact = _as_bool(args.get("compact"), default=False)
        if "msg_ids" in args:
            ids = args["msg_ids"]
            if "msg_id" in args or not isinstance(ids, list):
                raise ValidationError("Provide only msg_ids for a batch")
            allowed = {"msg_ids", "agent", "compact", "mark_read", "ack", "force", "reason", "caller_session"}
            if self.store.mailbox:
                allowed.add("store_id")
            if args.keys() - allowed:
                raise ValidationError("Unexpected batch read argument")
            if any(_as_bool(args.get(k), default=False) for k in ("mark_read", "ack", "force")):
                raise ValidationError("Batch reads are read-only")
            agent = self._resolve_agent(args.get("agent"), required=True)
            assert agent is not None
            if self.default_agent and self.default_agent != agent:
                raise ValidationError("Batch identity mismatch")
            return compact_batch(self.store.read_direct_batch(ids, agent, session))
        msg_id = _as_optional_str(args.get("msg_id"), "msg_id")
        if not msg_id:
            raise ValidationError("msg_id is required")
        _as_optional_str(args.get("caller_session"), "caller_session")
        agent_id = self._resolve_agent(args.get("agent"), required=False)
        # Same default as the CLI: reading never hides a message from others' monitors.
        mark_read = _as_bool(args.get("mark_read"), default=False)
        if mark_read and not agent_id:
            raise ValidationError(
                "agent is required when mark_read=true (pass 'agent' or configure --agent / AGENT_MAIL_AGENT)"
            )
        ack = _as_bool(args.get("ack"), default=False)
        if ack and not agent_id:
            raise ValidationError(
                "agent is required when ack=true (pass 'agent' or configure --agent / AGENT_MAIL_AGENT)"
            )
        result = self.store.read_message(
            msg_id=msg_id,
            agent_id=agent_id,
            mark_read=mark_read,
            ack=ack,
            force=_as_bool(args.get("force"), default=False),
            reason=_as_str(args.get("reason"), "", "reason"),
        )
        return compact_read(result) if compact else result

    def _tool_thread(self, args: Dict[str, Any]) -> Dict[str, Any]:
        thread_id = _as_optional_str(args.get("thread_id"), "thread_id")
        if not thread_id:
            raise ValidationError("thread_id is required")
        agent_id = self._resolve_agent(args.get("agent"), required=False)
        mark_read = _as_bool(args.get("mark_read"), default=False)
        if mark_read and not agent_id:
            raise ValidationError(
                "agent is required when mark_read=true (pass 'agent' or configure --agent / AGENT_MAIL_AGENT)"
            )
        return self.store.get_thread(
            thread_id=thread_id,
            agent_id=agent_id,
            mark_read=mark_read,
        )

    def _tool_ack(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        msg_ids = args.get("msg_ids")
        if msg_ids is None:
            raise ValidationError("msg_ids is required")
        return self.store.mark_messages(
            agent_id=agent_id,
            msg_ids=msg_ids,
            read=_as_bool(args.get("read"), default=True),
            ack=_as_bool(args.get("ack"), default=True),
            archive=_as_bool(args.get("archive"), default=False),
            force=_as_bool(args.get("force"), default=False),
            reason=_as_str(args.get("reason"), "", "reason"),
        )

    def _tool_claim_acquire(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        repo = _as_str(args.get("repo"), "", "repo")
        paths = args.get("paths")
        if paths is None:
            raise ValidationError("paths is required")
        ttl = args.get("ttl")
        if ttl is None or (isinstance(ttl, str) and not ttl.strip()):
            ttl = "30m"
        return self.store.acquire_claim(
            agent_id=agent_id,
            repo=repo,
            paths=paths,
            branch=_as_str(args.get("branch"), "", "branch"),
            plan_id=_as_str(args.get("plan_id"), "", "plan_id"),
            ttl=ttl,
            note=_as_str(args.get("note"), "", "note"),
            force=_as_bool(args.get("force"), default=False),
        )

    def _tool_claim_list(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self.store.list_claims(
            repo=_as_optional_str(args.get("repo"), "repo"),
            plan_id=_as_optional_str(args.get("plan_id"), "plan_id"),
            agent_id=_as_optional_str(args.get("agent"), "agent"),
            include_inactive=_as_bool(args.get("include_inactive"), default=False),
        )

    def _tool_claim_release(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        claim_id = _as_optional_str(args.get("claim_id"), "claim_id")
        if not claim_id:
            raise ValidationError("claim_id is required")
        return self.store.release_claim(
            agent_id=agent_id,
            claim_id=claim_id,
            force=_as_bool(args.get("force"), default=False),
        )

    def _tool_sync(self, args: Dict[str, Any]) -> Dict[str, Any]:
        remote = _as_optional_str(args.get("remote"), "remote") or "origin"
        return sync_store(
            home=self.store.home,
            remote=remote,
            branch=_as_optional_str(args.get("branch"), "branch"),
            commit_message=_as_optional_str(
                args.get("commit_message"), "commit_message"
            ),
            pull_only=_as_bool(args.get("pull_only"), default=False),
            node=self.store.node,
        )

    def _tool_session_register(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(args.get("agent"), required=True)
        assert agent_id is not None
        return self.router.register_session(
            agent=agent_id,
            session_id=_as_optional_str(args.get("session_id"), "session_id"),
            label=_as_str(args.get("label"), "", "label"),
            role=_as_optional_str(args.get("role"), "role") or "worker",
            workspace=_as_str(args.get("workspace"), "", "workspace"),
            owned_threads=args.get("owned_threads"),
            owned_plans=args.get("owned_plans"),
            keywords=args.get("keywords"),
            wake_mode=_as_optional_str(args.get("wake_mode"), "wake_mode") or "wait",
            resume_id=_as_str(args.get("resume_id"), "", "resume_id"),
            state=_as_optional_str(args.get("state"), "state") or "idle",
            ttl_seconds=_as_float(args.get("ttl_seconds"), default=120.0, field_name="ttl_seconds"),
            pid=_as_optional_int(args.get("pid"), "pid"),
        )

    def _tool_session_list(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self.router.list_sessions(
            agent=_as_optional_str(args.get("agent"), "agent"),
            include_stale=_as_bool(args.get("include_stale"), default=False),
        )

    def _tool_session_offers(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self.router.list_offers(
            session_id=_as_optional_str(args.get("session_id"), "session_id"),
            agent=_as_optional_str(args.get("agent"), "agent"),
            status=_as_optional_str(args.get("status"), "status") or "pending",
            include_expired=_as_bool(args.get("include_expired"), default=False),
        )

    def _tool_session_accept(self, args: Dict[str, Any]) -> Dict[str, Any]:
        offer_id = _as_optional_str(args.get("offer_id"), "offer_id")
        if not offer_id:
            raise ValidationError("offer_id is required")
        return slim_session_accept(
            self.router.accept_offer(
                offer_id=offer_id,
                session_id=_as_optional_str(args.get("session_id"), "session_id"),
            )
        )

    def _tool_session_decline(self, args: Dict[str, Any]) -> Dict[str, Any]:
        offer_id = _as_optional_str(args.get("offer_id"), "offer_id")
        if not offer_id:
            raise ValidationError("offer_id is required")
        return self.router.decline_offer(
            offer_id=offer_id,
            session_id=_as_optional_str(args.get("session_id"), "session_id"),
            reason=_as_str(args.get("reason"), "", "reason"),
            offer_ttl_seconds=_as_float(
                args.get("offer_ttl_seconds"), default=60.0, field_name="offer_ttl_seconds"
            ),
            unmatched_policy=_as_optional_str(args.get("unmatched_policy"), "unmatched_policy")
            or "wait",
        )

    def _tool_session_transfer(self, args: Dict[str, Any]) -> Dict[str, Any]:
        offer_id = _as_optional_str(args.get("offer_id"), "offer_id")
        if not offer_id:
            raise ValidationError("offer_id is required")
        to_session = _as_optional_str(args.get("to_session"), "to_session")
        if not to_session:
            raise ValidationError("to_session is required")
        return self.router.transfer_offer(
            offer_id=offer_id,
            to_session=to_session,
            from_session=_as_optional_str(args.get("from_session"), "from_session"),
            reason=_as_str(args.get("reason"), "", "reason"),
            offer_ttl_seconds=_as_float(
                args.get("offer_ttl_seconds"), default=60.0, field_name="offer_ttl_seconds"
            ),
        )

    # ------------------------------------------------------------------
    # MCP resource handlers
    # ------------------------------------------------------------------

    def _read_resource(self, uri: str) -> Dict[str, Any]:
        if uri == "agent-mail://peers":
            data: Any = self.store.list_peers()
        elif uri == "agent-mail://plans":
            data = self.store.list_plans()
        elif uri == "agent-mail://claims":
            data = self.store.list_claims()
        elif uri.startswith("agent-mail://plan/"):
            plan_id = unquote(uri[len("agent-mail://plan/") :]).strip()
            if not plan_id:
                raise _JsonRpcError(
                    ERR_RESOURCE_NOT_FOUND,
                    f"Resource not found: {uri}",
                    data={"uri": uri},
                )
            try:
                data = self.store.get_plan(plan_id)
            except AgentMailError as exc:
                raise _JsonRpcError(
                    ERR_RESOURCE_NOT_FOUND,
                    str(exc),
                    data={"uri": uri, "error": type(exc).__name__},
                ) from exc
        elif uri.startswith("agent-mail://message/"):
            msg_id = unquote(uri[len("agent-mail://message/") :]).strip()
            if not msg_id:
                raise _JsonRpcError(
                    ERR_RESOURCE_NOT_FOUND,
                    f"Resource not found: {uri}",
                    data={"uri": uri},
                )
            try:
                data = self.store.read_message(
                    msg_id,
                    agent_id=self.default_agent,
                    mark_read=False,
                    ack=False,
                )
            except AgentMailError as exc:
                raise _JsonRpcError(
                    ERR_RESOURCE_NOT_FOUND,
                    str(exc),
                    data={"uri": uri, "error": type(exc).__name__},
                ) from exc
        else:
            raise _JsonRpcError(
                ERR_RESOURCE_NOT_FOUND,
                f"Unknown resource URI: {uri}",
                data={"uri": uri},
            )

        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, ensure_ascii=False, indent=2),
                }
            ]
        }

    # ------------------------------------------------------------------
    # JSON-RPC / MCP request dispatch
    # ------------------------------------------------------------------

    def _dispatch_request(self, method: str, params: Dict[str, Any]) -> Any:
        if self.store.mailbox and method.startswith("resources/"):
            if method=="resources/list":
                return {"resources":[]}
            if method=="resources/templates/list":
                return {"resourceTemplates":[]}
            raise _JsonRpcError(ERR_INVALID_PARAMS,"No external resources")
        if method == "initialize":
            requested_version = params.get("protocolVersion")
            if (
                isinstance(requested_version, str)
                and requested_version in SUPPORTED_PROTOCOL_VERSIONS
            ):
                negotiated = requested_version
            else:
                negotiated = DEFAULT_PROTOCOL_VERSION
            return {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {},
                    "resources": {},
                },
                "serverInfo": {
                    "name": "agent-mail",
                    "version": __version__,
                },
            }

        if method == "ping":
            return {}

        if method == "tools/list":
            return {"tools": self._tools}

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise _JsonRpcError(
                    ERR_INVALID_PARAMS,
                    "Missing or invalid 'name' in tools/call params",
                )
            raw_args = params.get("arguments")
            if raw_args is None:
                tool_args: Dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                tool_args = raw_args
            else:
                raise _JsonRpcError(
                    ERR_INVALID_PARAMS,
                    "'arguments' in tools/call must be a JSON object",
                )

            meta = params.get("_meta")

            def invoke(server, args):
                if tool_name == "mail_read" and "msg_ids" in args:
                    return server._tool_read(args, _resolve_caller_session(meta, args))
                return server._handlers[tool_name](args)

            if self.store.mailbox:
                from . import mailboxes as mb
                box = self.store.mailbox
                try:
                    identity = self.default_agent or box["me"]
                    mb.require(
                        mb.open_box(box).home == self.store.home
                        and identity in mb.senders(box)
                        and tool_name in [t["name"] for t in self._tools]
                        and not any(tool_args.get(k) for k in ("mark_read", "ack", "force"))
                        and tool_args.get("agent", identity) == identity
                        and tool_args.get("store_id", box["store_id"]) == box["store_id"],
                        "External mailbox is scoped and read-only",
                    )
                    scoped = self
                    if mb.team(box):
                        from .team_delivery import VerifiedInbox
                        scoped = AgentMailMCPServer(VerifiedInbox(self.store, identity), identity)
                    elif tool_name == "mail_read" and "msg_ids" in tool_args:
                        raise ValidationError("External batch reads require a signed team mailbox")
                    if tool_name == "mail_draft":
                        msg = scoped.store.read_message(tool_args["msg_id"], agent_id=identity)
                        mb.require(
                            not box.get("observe") and (mb.team(box) or msg["from"] in box["peers"])
                            and msg["to"] == [identity] and msg["from"] != identity
                            and not msg["is_acked"] and not msg["is_archived"]
                            and isinstance(tool_args["body"], str) and len(tool_args["body"]) <= 50000,
                            "Invalid draft",
                        )
                        self.store._atomic_write_json(
                            self.store.tmp_dir / ("draft-" + msg["id"] + ".json"),
                            {"body": tool_args["body"]},
                        )
                        data = {"draft_for": msg["id"]}
                    else:
                        data = invoke(scoped, dict(tool_args, agent=identity))
                    return _tool_result(mb.tag(box, {"data": data, "identity": identity}))
                except (AgentMailError,KeyError,ValueError,TypeError,OSError) as exc:
                    return _tool_result({'error':str(exc)},is_error=True)
            if tool_name not in self._handlers:
                return _tool_result(
                    {
                        "error": "unknown_tool",
                        "message": f"Unknown tool: {tool_name}",
                    },
                    is_error=True,
                )

            try:
                send_caller = _resolve_caller_session(meta, tool_args) if tool_name == "mail_send" else None
                result = invoke(self, tool_args)
                if tool_name == "mail_send" and self.default_agent == result.get("from") in ("codex", "agy"):
                    # The MCP process can serve many sessions. Use per-call host metadata
                    # (or caller_session fallback verified downstream). Never use target_session.
                    if send_caller:
                        from .desktop import after_send
                        after_send(self.store, result, caller=send_caller)
                if tool_name == "mail_send" and tool_args.get("compact"):
                    result = compact_receipt(result)
                return _tool_result(result, is_error=False)
            except ClaimConflictError as exc:
                return _tool_result(
                    {
                        "error": "claim_conflict",
                        "message": str(exc),
                        "conflicts": exc.conflicts,
                    },
                    is_error=True,
                )
            except (AgentMailError, KeyError, ValueError, TypeError, OSError) as exc:
                return _tool_result(
                    {
                        "error": type(exc).__name__,
                        "message": str(exc),
                    },
                    is_error=True,
                )

        if method == "resources/list":
            return {"resources": STATIC_RESOURCES}

        if method == "resources/templates/list":
            return {"resourceTemplates": RESOURCE_TEMPLATES}

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                raise _JsonRpcError(
                    ERR_INVALID_PARAMS,
                    "Missing or invalid 'uri' in resources/read params",
                )
            return self._read_resource(uri.strip())

        raise _JsonRpcError(ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

    def handle_message(self, message: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(message, dict):
            return _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid Request")

        is_notification = "id" not in message
        req_id = message.get("id")
        method = message.get("method")

        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return _jsonrpc_error(req_id, ERR_INVALID_REQUEST, "Invalid Request: missing method")

        # Notifications never receive a response (including notifications/initialized,
        # notifications/cancelled, and any unknown notification methods).
        if is_notification:
            return None

        raw_params = message.get("params")
        if raw_params is None:
            params: Dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return _jsonrpc_error(
                req_id,
                ERR_INVALID_PARAMS,
                "Invalid params: expected object",
            )

        try:
            result = self._dispatch_request(method, params)
            return _jsonrpc_result(req_id, result)
        except _JsonRpcError as exc:
            return _jsonrpc_error(req_id, exc.code, exc.message, data=exc.data)
        except Exception as exc:
            return _jsonrpc_error(
                req_id,
                ERR_INTERNAL,
                f"Internal error: {exc}",
            )

    def handle_raw_line(self, line: str) -> Optional[str]:
        stripped = line.strip()
        if not stripped:
            return None

        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            resp = _jsonrpc_error(None, ERR_PARSE, f"Parse error: {exc.msg}")
            return json.dumps(resp, ensure_ascii=False)

        if isinstance(payload, list):
            if not payload:
                resp = _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid Request: empty batch")
                return json.dumps(resp, ensure_ascii=False)
            responses: List[Dict[str, Any]] = []
            for item in payload:
                item_resp = self.handle_message(item)
                if item_resp is not None:
                    responses.append(item_resp)
            if not responses:
                return None
            return json.dumps(responses, ensure_ascii=False)

        resp = self.handle_message(payload)
        if resp is None:
            return None
        return json.dumps(resp, ensure_ascii=False)

    def serve_stdio(
        self,
        stdin: Optional[TextIO] = None,
        stdout: Optional[TextIO] = None,
    ) -> int:
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout

        try:
            while True:
                raw_line = in_stream.readline()
                if raw_line == "":
                    break
                response_line = self.handle_raw_line(raw_line)
                if response_line is not None:
                    out_stream.write(response_line + "\n")
                    out_stream.flush()
        except KeyboardInterrupt:
            pass
        return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amail-mcp",
        description="Zero-dependency MCP stdio JSON-RPC 2.0 server for agent_mail",
    )
    parser.add_argument("--mailbox",help="Restrict this process to a single external mailbox")
    parser.add_argument(
        "--home",
        default=None,
        help="Path to agent_mail store (default: $AGENT_MAIL_HOME or ~/.agent_mail)",
    )
    parser.add_argument(
        "--agent",
        default=None,
        help="Default agent ID for tools (default: $AGENT_MAIL_AGENT)",
    )
    parser.add_argument(
        "--node",
        default=None,
        help="Override node/machine name (default: $AGENT_MAIL_NODE or hostname)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"amail-mcp {__version__}",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    home = args.home if args.home is not None else (os.environ.get("AGENT_MAIL_HOME", "").strip() or None)
    node = args.node if args.node is not None else (os.environ.get("AGENT_MAIL_NODE", "").strip() or None)
    default_agent = (
        args.agent
        if args.agent is not None
        else (os.environ.get("AGENT_MAIL_AGENT", "").strip() or None)
    )

    if args.mailbox:
        from . import mailboxes as mb
        if args.home or args.node:
            parser.error("External connection fixes home and node")
        store = mb.open_box(mb.get(args.mailbox))
        default_agent = args.agent or store.mailbox["me"]
        if default_agent not in mb.senders(store.mailbox):
            parser.error("Select a mounted local identity in this mailbox")
    else:
        store = MailStore(home=home, node=node)
    server = AgentMailMCPServer(store=store, default_agent=default_agent)
    return server.serve_stdio()


if __name__ == "__main__":
    sys.exit(main())
