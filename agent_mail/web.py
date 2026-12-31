from __future__ import annotations

import argparse
from collections import OrderedDict
import copy
from datetime import datetime
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser

from . import __version__, afk, contact_notes
from .models import MESSAGE_TYPES, PLAN_STATUSES, Message, parse_iso, utc_now
from .store import (
    AgentMailError,
    AmbiguousIDError,
    ClaimConflictError,
    MailStore,
    NotFoundError,
    ValidationError,
    _build_reply_lookup,
    _recipient_matches_agent,
    message_requires_reply,
)
from .sync import SyncError, _find_git, sync_store
from .team import is_directory_message, is_system_message

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_AGENT = "human"
MAX_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB

SYSTEM_CONTROL_REF = "amail:directory:v1"
SYSTEM_INVITE_PREFIX = "[amail-invite:v1] "
ATTENTION_TYPES: Set[str] = {
    "blocker",
    "question",
    "review.request",
    "review_request",
    "approval",
    "task",
}
ATTENTION_PRIORITIES: Set[str] = {"high", "urgent"}
VALID_VIEWS: Tuple[str, ...] = ("all", "inbox", "attention", "sent", "archived")
VALID_SCOPES: Tuple[str, ...] = ("mine", "repo", "system")

STATIC_MIME_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


class _HTTPError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        code: str = "error",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.extra = extra or {}


# ----------------------------------------------------------------------
# Input / query parsing helpers
# ----------------------------------------------------------------------


def _query_str(qs: Dict[str, List[str]], key: str, default: Optional[str] = None) -> Optional[str]:
    values = qs.get(key)
    if not values:
        return default
    raw = values[0].strip()
    return raw if raw != "" else default


def _query_bool(qs: Dict[str, List[str]], key: str, default: bool = False) -> bool:
    values = qs.get(key)
    if not values:
        return default
    raw = values[0].strip().lower()
    if raw == "":
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValidationError(f"Invalid boolean query parameter {key}={values[0]!r}")


def _query_int(
    qs: Dict[str, List[str]],
    key: str,
    default: int,
    minimum: int = 0,
) -> int:
    values = qs.get(key)
    if not values or values[0].strip() == "":
        return default
    try:
        parsed = int(values[0].strip())
    except ValueError as exc:
        raise ValidationError(f"Query parameter {key!r} must be an integer") from exc
    if parsed < minimum:
        raise ValidationError(f"Query parameter {key!r} must be >= {minimum}")
    return parsed


def _body_bool(body: Dict[str, Any], key: str, default: bool) -> bool:
    if key not in body or body[key] is None:
        return default
    val = body[key]
    if isinstance(val, bool):
        return val
    raise ValidationError(f"{key!r} must be a boolean")


def _body_str(body: Dict[str, Any], key: str, default: str = "") -> str:
    if key not in body or body[key] is None:
        return default
    val = body[key]
    if not isinstance(val, str):
        raise ValidationError(f"{key!r} must be a string")
    return val


def _body_optional_str(body: Dict[str, Any], key: str) -> Optional[str]:
    if key not in body or body[key] is None:
        return None
    val = body[key]
    if not isinstance(val, str):
        raise ValidationError(f"{key!r} must be a string")
    cleaned = val.strip()
    return cleaned if cleaned else None


def _body_str_list(body: Dict[str, Any], key: str) -> Optional[Union[str, List[str]]]:
    if key not in body or body[key] is None:
        return None
    val = body[key]
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        out: List[str] = []
        for item in val:
            if not isinstance(item, str):
                raise ValidationError(f"{key!r} must be a list of strings")
            out.append(item)
        return out
    raise ValidationError(f"{key!r} must be a string or list of strings")


# ----------------------------------------------------------------------
# Store query & enrichment helpers
# ----------------------------------------------------------------------


_GIT_STATUS_TTL = 30.0
_GIT_STATUS_CACHE_MAX_SIZE = 128
_GIT_STATUS_CACHE_LOCK = threading.Lock()
_GIT_STATUS_CACHE: "OrderedDict[str, Tuple[Tuple[int, int, int], float, Dict[str, Any]]]" = OrderedDict()
_OVERVIEW_CACHE_TTL = 30.0
_REMOTE_SECTION_RE = re.compile(r'^\[remote\s+"([^"]+)"\]$', re.IGNORECASE)


def _env_access_log_enabled() -> bool:
    return os.environ.get("AMAIL_WEB_ACCESS_LOG", "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_git_dir(home: Path) -> Optional[Path]:
    dot_git = home / ".git"
    if not dot_git.exists():
        return None
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            return None
        if first_line.lower().startswith("gitdir:"):
            raw = first_line.split(":", 1)[1].strip()
            if raw:
                target = Path(raw)
                return target if target.is_absolute() else (home / target).resolve()
    return None


def _git_config_path(git_dir: Path) -> Path:
    commondir = git_dir / "commondir"
    if commondir.is_file():
        try:
            rel = commondir.read_text(encoding="utf-8", errors="replace").strip()
            if rel:
                common = Path(rel)
                base = common if common.is_absolute() else (git_dir / common).resolve()
                return base / "config"
        except OSError:
            pass
    return git_dir / "config"


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _git_dir_stamp(home: Path) -> Tuple[int, int, int]:
    git_dir = _resolve_git_dir(home)
    if git_dir is None:
        return (0, 0, 0)
    return (
        _stat_mtime_ns(git_dir / "HEAD"),
        _stat_mtime_ns(git_dir / "index"),
        _stat_mtime_ns(_git_config_path(git_dir)),
    )


def _read_git_remote(git_dir: Path) -> Optional[str]:
    config_path = _git_config_path(git_dir)
    try:
        lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    current_remote: Optional[str] = None
    first_url: Optional[str] = None
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            match = _REMOTE_SECTION_RE.match(line)
            current_remote = match.group(1) if match else None
            continue
        if current_remote is not None and "=" in line:
            key, val = line.split("=", 1)
            if key.strip().lower() == "url":
                url = val.strip()
                if url:
                    if current_remote == "origin":
                        return url
                    if first_url is None:
                        first_url = url
    return first_url


def _invalidate_git_status_cache(home: Path) -> None:
    cache_key = str(home.resolve())
    with _GIT_STATUS_CACHE_LOCK:
        _GIT_STATUS_CACHE.pop(cache_key, None)


def clear_git_status_cache() -> None:
    """Clear the in-process git status TTL cache."""
    with _GIT_STATUS_CACHE_LOCK:
        _GIT_STATUS_CACHE.clear()


def _get_git_status(home: Path, *, ttl: float = _GIT_STATUS_TTL) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "is_repo": False,
        "remote": None,
        "branch": None,
        "commit": None,
        "dirty": False,
    }
    if not home.exists():
        return empty
    git_dir = _resolve_git_dir(home)
    if git_dir is None:
        return empty

    cache_key = str(home.resolve())
    git_stamp = (
        _stat_mtime_ns(git_dir / "HEAD"),
        _stat_mtime_ns(git_dir / "index"),
        _stat_mtime_ns(_git_config_path(git_dir)),
    )
    now = time.monotonic()
    with _GIT_STATUS_CACHE_LOCK:
        cached = _GIT_STATUS_CACHE.get(cache_key)
        if cached is not None and cached[0] == git_stamp and now < cached[1]:
            _GIT_STATUS_CACHE.move_to_end(cache_key)
            return dict(cached[2])

    git_bin = _find_git()
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"

    try:
        proc = subprocess.run(
            [git_bin, "--no-optional-locks", "status", "--porcelain=v2", "--branch"],
            cwd=str(home),
            capture_output=True,
            text=True,
            env=env,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return empty

    if proc.returncode != 0:
        return empty

    branch: Optional[str] = None
    commit: Optional[str] = None
    dirty = False
    for line in proc.stdout.splitlines():
        if line.startswith("# branch.oid "):
            oid = line[len("# branch.oid "):].strip()
            if oid and oid != "(initial)":
                commit = oid[:7]
        elif line.startswith("# branch.head "):
            head = line[len("# branch.head "):].strip()
            if head == "(detached)":
                branch = "HEAD"
            elif head:
                branch = head
        elif line.startswith("# "):
            continue
        elif line.strip():
            dirty = True

    result: Dict[str, Any] = {
        "is_repo": True,
        "remote": _read_git_remote(git_dir),
        "branch": branch,
        "commit": commit,
        "dirty": dirty,
    }
    post_stamp = (
        _stat_mtime_ns(git_dir / "HEAD"),
        _stat_mtime_ns(git_dir / "index"),
        _stat_mtime_ns(_git_config_path(git_dir)),
    )
    with _GIT_STATUS_CACHE_LOCK:
        _GIT_STATUS_CACHE[cache_key] = (post_stamp, time.monotonic() + max(0.0, float(ttl)), result)
        _GIT_STATUS_CACHE.move_to_end(cache_key)
        while len(_GIT_STATUS_CACHE) > _GIT_STATUS_CACHE_MAX_SIZE:
            _GIT_STATUS_CACHE.popitem(last=False)
    return dict(result)


def _is_addressed_to(msg: Message, agent_id: str, agent_plans: Set[str]) -> bool:
    if msg.from_agent == agent_id:
        return any(_recipient_matches_agent(r, agent_id) for r in msg.to)

    all_recipients = set(msg.to) | set(msg.cc)
    if any(_recipient_matches_agent(r, agent_id) for r in all_recipients):
        return True
    if "@" in agent_id and "@" in msg.from_agent:
        from .team import includes
        return any(includes(r, agent_id, msg.refs) for r in msg.to)
    if "all" in all_recipients or "*" in all_recipients:
        return True
    for recipient in all_recipients:
        if recipient.startswith("@plan:") and recipient[6:] in agent_plans:
            return True
        if recipient == "@plan" and msg.plan_id and msg.plan_id in agent_plans:
            return True
    return False


def _is_team_relevant(msg: Message, agent_id: str, agent_plans: Set[str]) -> bool:
    """Whether a message belongs in agent_id's default 'all' view.

    For local internal mailboxes (no '@' in agent_id), all workspace messages
    are relevant. For team mailboxes (<name>@<user>), scope to messages sent by
    or addressed to agent_id; for the human owner (human@<user>), also include
    messages involving their own local agents (<agent>@<user>), while excluding
    unrelated third-party peer-to-peer conversations.
    """
    if "@" not in agent_id:
        return True
    if msg.from_agent == agent_id or _is_addressed_to(msg, agent_id, agent_plans):
        return True
    if agent_id.startswith("human@"):
        owner_user = agent_id.split("@", 1)[1]
        user_suffix = "@" + owner_user
        if msg.from_agent.endswith(user_suffix):
            return True
        for recipient in (*msg.to, *msg.cc):
            if recipient.endswith(user_suffix) or recipient in (
                "all@all",
                "agents@all",
                "human@all",
            ):
                return True
            if recipient.startswith("#") and any(
                ref.startswith("amail:member:") and ref.endswith(user_suffix)
                for ref in msg.refs
            ):
                return True
    return False


def _message_flags(
    msg: Message,
    agent_id: str,
    read_ids: Set[str],
    acked_ids: Set[str],
    archived_ids: Set[str],
    *,
    addressed: Optional[bool] = None,
) -> Tuple[bool, bool, bool]:
    if addressed is False or (
        msg.from_agent == agent_id
        and not any(_recipient_matches_agent(r, agent_id) for r in msg.to)
    ):
        is_read = True
    else:
        is_read = msg.id in read_ids
    is_acked = msg.id in acked_ids
    is_archived = msg.id in archived_ids
    return is_read, is_acked, is_archived


def _is_system_message(msg: Message) -> bool:
    return is_system_message(msg)


def _is_actionable_message(msg: Message) -> bool:
    if _is_system_message(msg):
        return False
    priority = str(getattr(msg, "priority", "") or "").lower()
    return (
        bool(msg.expects_reply)
        or msg.type in ATTENTION_TYPES
        or priority in ATTENTION_PRIORITIES
    )


def _needs_attention(
    msg: Message,
    agent_id: str,
    agent_plans: Set[str],
    is_read: bool,
    is_acked: bool,
    is_archived: bool,
    replies=None,
) -> bool:
    if _is_system_message(msg):
        return False
    if is_archived or is_acked or (replies is not None and replies.is_replied(msg, agent_id)):
        return False
    if not _is_addressed_to(msg, agent_id, agent_plans):
        return False
    return _is_actionable_message(msg)


def _matches_search(msg: Message, q_lower: str) -> bool:
    haystacks: List[str] = [
        msg.subject,
        msg.body,
        msg.from_agent,
        msg.plan_id or "",
        msg.repo,
        msg.branch,
    ]
    haystacks.extend(msg.to)
    haystacks.extend(msg.cc)
    haystacks.extend(msg.touched_files)
    for text in haystacks:
        if text and q_lower in text.lower():
            return True
    return False


def _enrich_claim(claim: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    current = now or utc_now()
    enriched = dict(claim)
    if enriched.get("is_active") and enriched.get("expires_at"):
        try:
            remaining = int((parse_iso(str(enriched["expires_at"])) - current).total_seconds())
            enriched["remaining_seconds"] = max(0, remaining)
        except ValueError:
            enriched["remaining_seconds"] = 0
    else:
        enriched["remaining_seconds"] = 0
    return enriched


def _inherit_reply_recipients(parent: Message, from_agent: str) -> List[str]:
    if parent.from_agent == "@all":
        raise ValidationError("Invalid reply address. Choose a recipient explicitly.")
    recipients: List[str] = []
    seen: Set[str] = set()
    for candidate in [parent.from_agent, *parent.to]:
        cleaned = (candidate or "").strip()
        if not cleaned or cleaned in (from_agent, "@all") or cleaned in seen:
            continue
        seen.add(cleaned)
        recipients.append(cleaned)
    if not recipients and parent.from_agent:
        recipients.append(parent.from_agent)
    return recipients


# ----------------------------------------------------------------------
# API service layer
# ----------------------------------------------------------------------


def _mail_counts(store, agent_id, messages, replies):
    read, acked, archived = store._load_merged_cursor(agent_id)
    plans = store._plan_ids_for_agent(agent_id)
    resolved = store._resolved_reviews(agent_id, messages)
    unread = attention = pending_ack = 0
    total_messages = 0
    system_notice_count = 0
    for msg in messages:
        if _is_system_message(msg):
            if msg.id not in archived and _is_addressed_to(msg, agent_id, plans):
                system_notice_count += 1
            continue
        if _is_team_relevant(msg, agent_id, plans):
            total_messages += 1
        if msg.id in archived or not _is_addressed_to(msg, agent_id, plans):
            continue
        seen, done, _ = _message_flags(msg, agent_id, read, acked, archived, addressed=True)
        unread += int(not seen)
        if replies.is_replied(msg, agent_id):
            pending_ack += int(not done)
        elif msg.id not in resolved and not done and _is_actionable_message(msg):
            attention += 1
    return {
        "unread": unread,
        "attention": attention,
        "awaiting_ack": pending_ack,
        "total_messages": total_messages,
        "system_notice_count": system_notice_count,
    }


def mark_all_read(store: MailStore, agent_id: str) -> Dict[str, Any]:
    """Atomically mark all unread unarchived messages addressed to agent_id as read."""
    clean_agent = store._validate_agent_id(agent_id)
    read_ids, acked_ids, archived_ids = store._load_merged_cursor(clean_agent)
    agent_plans = store._plan_ids_for_agent(clean_agent)
    unread_ids: List[str] = []
    for msg in store._iter_messages(reverse=False):
        if _is_system_message(msg):
            continue
        if msg.id in archived_ids or not _is_addressed_to(msg, clean_agent, agent_plans):
            continue
        is_read, _is_acked, _is_archived = _message_flags(
            msg, clean_agent, read_ids, acked_ids, archived_ids, addressed=True
        )
        if not is_read:
            unread_ids.append(msg.id)
    if not unread_ids:
        return {
            "agent_id": clean_agent,
            "updated": 0,
            "updated_ids": [],
            "cursor": None,
        }
    cursor = store.mark_messages(
        agent_id=clean_agent,
        msg_ids=unread_ids,
        read=True,
        ack=False,
        archive=False,
    )
    return {
        "agent_id": clean_agent,
        "updated": len(cursor["updated_ids"]),
        "updated_ids": cursor["updated_ids"],
        "cursor": cursor,
    }


class AgentMailWebAPI:
    """Stateless REST API service backed by MailStore."""

    def __init__(self, store: MailStore, default_agent: str = DEFAULT_AGENT) -> None:
        self.store = store
        self.default_agent = (default_agent or "").strip() or DEFAULT_AGENT
        self._overview_lock = threading.Lock()
        self._overview_cache: Dict[str, Tuple[str, Tuple[int, int, int], float, Dict[str, Any]]] = {}

    def _invalidate_overview_cache(self) -> None:
        with self._overview_lock:
            self._overview_cache.clear()

    def _resolve_agent(self, value: Optional[str]) -> str:
        resolved = (value or "").strip() or self.default_agent
        return self.store._validate_agent_id(resolved, field_name="agent")

    def get_overview(self, agent: Optional[str] = None) -> Dict[str, Any]:
        from .mailbox_api import revision

        agent_id = self._resolve_agent(agent)
        rev = revision(self.store)
        git_stamp = _git_dir_stamp(self.store.home)
        now = time.monotonic()
        with self._overview_lock:
            cached = self._overview_cache.get(agent_id)
            if (
                cached is not None
                and cached[0] == rev
                and cached[1] == git_stamp
                and now < cached[2]
            ):
                return copy.deepcopy(cached[3])

        all_msgs = list(self.store._iter_messages(reverse=True))
        counts = _mail_counts(self.store, agent_id, all_msgs, _build_reply_lookup(all_msgs))
        counts.pop("awaiting_ack", None)  # Only the mailbox list exposes this separate counter.
        counts.pop("system_notice_count", None)
        active_plans = self.store.list_plans(status="active")
        active_claims = self.store.list_claims(include_inactive=False)
        claim_conflicts = self.store.detect_claim_conflicts()
        peers = self.store.list_peers()

        overview: Dict[str, Any] = {
            "home": str(self.store.home),
            "node": self.store.node,
            "default_agent": self.default_agent,
            "afk": afk.status(self.store.home),
            "agent": agent_id,
            "version": __version__,
            "git": _get_git_status(self.store.home),
            "claim_conflicts": claim_conflicts,
            "counts": {
                **counts,
                "active_plans": len(active_plans),
                "active_claims": len(active_claims),
                "claim_conflicts": len(claim_conflicts),
                "peers": len(peers),
            },
        }
        with self._overview_lock:
            self._overview_cache[agent_id] = (
                rev,
                git_stamp,
                time.monotonic() + _OVERVIEW_CACHE_TTL,
                overview,
            )
        return copy.deepcopy(overview)

    def list_messages(
        self,
        agent: Optional[str] = None,
        view: str = "all",
        unread: bool = False,
        plan_id: Optional[str] = None,
        msg_type: Optional[str] = None,
        from_agent: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        scope: str = "mine",
        include_system: bool = False,
    ) -> Dict[str, Any]:
        agent_id = self._resolve_agent(agent)
        clean_view = (view or "all").strip().lower()
        if clean_view not in VALID_VIEWS:
            raise ValidationError(
                f"Invalid view {view!r}; expected one of {', '.join(VALID_VIEWS)}"
            )
        clean_scope = (scope or "mine").strip().lower()
        if clean_scope not in VALID_SCOPES:
            raise ValidationError(
                f"Invalid scope {scope!r}; expected one of {', '.join(VALID_SCOPES)}"
            )
        show_system = bool(include_system or clean_scope == "system")
        if msg_type is not None and msg_type not in MESSAGE_TYPES:
            raise ValidationError(
                f"Invalid type {msg_type!r}; expected one of {MESSAGE_TYPES}"
            )

        all_msgs = list(self.store._iter_messages(reverse=True))
        reply_lookup = _build_reply_lookup(all_msgs)
        resolved = self.store._resolved_reviews(agent_id, all_msgs)
        thread_counts: Dict[str, int] = {}
        for msg in all_msgs:
            tid = msg.thread_id or msg.id
            thread_counts[tid] = thread_counts.get(tid, 0) + 1

        read_ids, acked_ids, archived_ids = self.store._load_merged_cursor(agent_id)
        agent_plans = self.store._plan_ids_for_agent(agent_id)
        q_lower = q.strip().lower() if q and q.strip() else None

        matched: List[Dict[str, Any]] = []
        system_notices: List[Dict[str, Any]] = []
        total = 0

        for msg in all_msgs:
            is_dir = is_directory_message(msg)
            is_system = is_dir or _is_system_message(msg)
            if is_system and not show_system:
                if clean_view in ("inbox", "all"):
                    if plan_id and msg.plan_id != plan_id:
                        continue
                    if from_agent and msg.from_agent != from_agent:
                        continue
                    addressed = _is_addressed_to(msg, agent_id, agent_plans)
                    is_read, is_acked, is_archived = _message_flags(
                        msg, agent_id, read_ids, acked_ids, archived_ids, addressed=addressed
                    )
                    if is_archived:
                        continue
                    if clean_view == "inbox" and not addressed:
                        continue
                    if clean_view == "all" and clean_scope != "repo" and not _is_team_relevant(msg, agent_id, agent_plans):
                        continue
                    if q_lower and not _matches_search(msg, q_lower):
                        continue
                    notice = self.store._message_summary(
                        msg,
                        is_read=True if is_dir else is_read,
                        is_acked=is_acked,
                        is_archived=is_archived,
                        is_replied=False,
                        needs_reply=False,
                        include_body=True,
                    )
                    if not is_dir:
                        notice["body_preview"] = msg.body_preview(max_chars=180)
                    system_notices.append(notice)
                continue

            if plan_id and msg.plan_id != plan_id:
                continue
            if msg_type and msg.type != msg_type:
                continue
            if from_agent and msg.from_agent != from_agent:
                continue

            addressed = _is_addressed_to(msg, agent_id, agent_plans)
            is_read, is_acked, is_archived = _message_flags(
                msg, agent_id, read_ids, acked_ids, archived_ids, addressed=addressed
            )
            if is_dir:
                is_read = True

            if clean_view == "all":
                if is_archived:
                    continue
                if clean_scope not in ("repo", "system") and not _is_team_relevant(msg, agent_id, agent_plans):
                    continue
            elif clean_view == "inbox":
                if is_archived or not addressed:
                    continue
            elif clean_view == "attention":
                if msg.id in resolved or not _needs_attention(msg, agent_id, agent_plans, is_read, is_acked, is_archived, reply_lookup):
                    continue
            elif clean_view == "sent":
                if msg.from_agent != agent_id:
                    continue
            elif clean_view == "archived":
                if not is_archived:
                    continue

            if unread and is_read:
                continue
            if q_lower and not _matches_search(msg, q_lower):
                continue

            total += 1
            if limit <= 0 or len(matched) < limit:
                is_replied = reply_lookup.is_replied(msg, agent_id)
                needs_reply = msg.id not in resolved and message_requires_reply(msg, agent_id) and not is_replied
                summary = self.store._message_summary(
                    msg,
                    is_read=is_read,
                    is_acked=is_acked,
                    is_archived=is_archived,
                    is_replied=is_replied,
                    needs_reply=needs_reply,
                    include_body=False,
                )
                if not is_dir:
                    summary["body_preview"] = msg.body_preview(max_chars=180)
                summary["reply_count"] = thread_counts.get(msg.thread_id or msg.id, 1)
                matched.append(summary)

        return {
            "messages": matched,
            "total": total,
            "agent": agent_id,
            "view": clean_view,
            "system_notice_count": len(system_notices),
            "system_notices": system_notices,
        }

    def get_message(
        self,
        msg_id: str,
        agent: Optional[str] = None,
        mark_read: bool = False,
        ack: bool = False,
        force: bool = False,
        reason: str = "",
    ) -> Dict[str, Any]:
        agent_id = self._resolve_agent(agent)
        msg = self.store.read_message(
            msg_id=msg_id,
            agent_id=agent_id,
            mark_read=mark_read,
            ack=ack,
            force=force,
            reason=reason,
        )
        return {"message": msg}

    def create_message(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        from_agent = (
            _body_optional_str(payload, "from_agent")
            or _body_optional_str(payload, "from")
            or self.default_agent
        )
        from_agent = self.store._validate_agent_id(from_agent, field_name="from_agent")

        to_raw = _body_str_list(payload, "to")
        cc_raw = _body_str_list(payload, "cc")
        subject = _body_str(payload, "subject", "")
        body = _body_str(payload, "body", "")
        msg_type = (
            _body_optional_str(payload, "msg_type")
            or _body_optional_str(payload, "type")
            or "note"
        )
        plan_id = _body_optional_str(payload, "plan_id")
        thread_id = _body_optional_str(payload, "thread_id")
        reply_to = _body_optional_str(payload, "reply_to")
        priority = _body_optional_str(payload, "priority") or "normal"
        expects_reply = _body_bool(payload, "expects_reply", default=False)
        repo = _body_str(payload, "repo", "")
        branch = _body_str(payload, "branch", "")
        commit = _body_str(payload, "commit", "")
        touched_files = _body_str_list(payload, "touched_files")
        refs = _body_str_list(payload, "refs")
        ack_reply_to = _body_bool(payload, "ack_reply_to", default=False)

        has_to = False
        if isinstance(to_raw, str):
            has_to = bool(to_raw.strip())
        elif isinstance(to_raw, list):
            has_to = any(item.strip() for item in to_raw)

        resolved_to: Optional[Union[str, List[str]]] = to_raw
        if reply_to and not has_to:
            parent, _path = self.store._resolve_message(reply_to)
            resolved_to = _inherit_reply_recipients(parent, from_agent)

        msg = self.store.send_message(
            from_agent=from_agent,
            to=resolved_to,
            cc=cc_raw,
            subject=subject,
            body=body,
            msg_type=msg_type,
            plan_id=plan_id,
            thread_id=thread_id,
            reply_to=reply_to,
            priority=priority,
            expects_reply=expects_reply,
            repo=repo,
            branch=branch,
            commit=commit,
            touched_files=touched_files,
            refs=refs,
            ack_reply_to=ack_reply_to,
        )
        return {"message": msg}

    def update_message_state(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(_body_optional_str(payload, "agent"))
        action = (_body_optional_str(payload, "action") or "").lower()
        raw_ids = payload.get("msg_ids") if "msg_ids" in payload else payload.get("ids")
        if action in ("mark_all_read", "mark-all-read") or raw_ids == ["*"]:
            result = mark_all_read(self.store, agent_id)
            self._invalidate_overview_cache()
            return result
        msg_ids = _body_str_list(payload, "msg_ids")
        if msg_ids is None:
            raise ValidationError("msg_ids is required")
        read = _body_bool(payload, "read", default=True)
        ack = _body_bool(payload, "ack", default=False)
        archive = _body_bool(payload, "archive", default=False)
        force = _body_bool(payload, "force", default=False)
        reason = _body_str(payload, "reason", "")

        cursor = self.store.mark_messages(
            agent_id=agent_id,
            msg_ids=msg_ids,
            read=read,
            ack=ack,
            archive=archive,
            force=force,
            reason=reason,
        )
        self._invalidate_overview_cache()
        return {"cursor": cursor}

    def get_thread(
        self,
        thread_id: str,
        agent: Optional[str] = None,
        mark_read: bool = False,
    ) -> Dict[str, Any]:
        agent_id = self._resolve_agent(agent)
        return self.store.get_thread(
            thread_id=thread_id,
            agent_id=agent_id,
            mark_read=mark_read,
        )

    def list_plans(self, status: Optional[str] = None) -> Dict[str, Any]:
        if status is not None and status not in PLAN_STATUSES:
            raise ValidationError(
                f"Invalid plan status {status!r}; expected one of {PLAN_STATUSES}"
            )
        plans = self.store.list_plans(status=status)

        msg_counts: Dict[str, int] = {}
        for msg in self.store._iter_messages(reverse=False):
            if msg.plan_id:
                msg_counts[msg.plan_id] = msg_counts.get(msg.plan_id, 0) + 1

        claim_counts: Dict[str, int] = {}
        for claim in self.store.list_claims(include_inactive=False):
            pid = claim.get("plan_id")
            if pid:
                claim_counts[pid] = claim_counts.get(pid, 0) + 1

        enriched: List[Dict[str, Any]] = []
        for plan in plans:
            item = dict(plan)
            pid = item.get("id", "")
            item["message_count"] = msg_counts.get(pid, 0)
            item["active_claim_count"] = claim_counts.get(pid, 0)
            enriched.append(item)

        return {"plans": enriched}

    def get_plan(self, plan_id: str, recent_messages: int = 30) -> Dict[str, Any]:
        plan = self.store.get_plan(plan_id=plan_id, recent_messages=recent_messages)
        now = utc_now()
        if isinstance(plan.get("active_claims"), list):
            plan["active_claims"] = [_enrich_claim(c, now=now) for c in plan["active_claims"]]
        return {"plan": plan}

    def create_plan(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        created_by = (
            _body_optional_str(payload, "created_by")
            or _body_optional_str(payload, "agent")
            or self.default_agent
        )
        title = _body_str(payload, "title", "")
        plan_id = _body_optional_str(payload, "plan_id")
        body = _body_str(payload, "body", "")
        repo = _body_str(payload, "repo", "")
        branch = _body_str(payload, "branch", "")
        participants = _body_str_list(payload, "participants")
        status = _body_optional_str(payload, "status") or "active"

        plan = self.store.create_plan(
            plan_id=plan_id,
            title=title,
            created_by=created_by,
            body=body,
            repo=repo,
            branch=branch,
            participants=participants,
            status=status,
        )
        return {"plan": plan}

    def add_plan_update(self, plan_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(_body_optional_str(payload, "agent"))
        note = _body_str(payload, "note", "")
        status = _body_optional_str(payload, "status")
        add_participants = _body_str_list(payload, "add_participants")

        update = self.store.update_plan(
            plan_id=plan_id,
            agent_id=agent_id,
            note=note,
            status=status,
            add_participants=add_participants,
        )
        plan = self.store.get_plan(plan_id=plan_id, recent_messages=30)
        now = utc_now()
        if isinstance(plan.get("active_claims"), list):
            plan["active_claims"] = [_enrich_claim(c, now=now) for c in plan["active_claims"]]
        return {"update": update, "plan": plan}

    def list_peers(self, agent: Optional[str] = None) -> Dict[str, Any]:
        peers = self.store.list_peers(agent_id=agent)
        notes = contact_notes.get_scope("internal")
        enriched: List[Dict[str, Any]] = []
        for peer in peers:
            item = dict(peer)
            entry = notes.get(item.get("agent_id", "")) or {}
            item["local_alias"] = entry.get("alias", "")
            item["local_note"] = entry.get("note", "")
            enriched.append(item)
        return {"peers": enriched}

    def register_peer(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(
            _body_optional_str(payload, "agent") or _body_optional_str(payload, "agent_id")
        )
        role = _body_str(payload, "role", "")
        capabilities = _body_str_list(payload, "capabilities")
        note = _body_str(payload, "note", "")
        repos = _body_str_list(payload, "repos")

        peer = self.store.register_agent(
            agent_id=agent_id,
            role=role,
            capabilities=capabilities,
            note=note,
            repos=repos,
        )
        return {"peer": peer}

    def list_claims(
        self,
        repo: Optional[str] = None,
        plan_id: Optional[str] = None,
        agent: Optional[str] = None,
        include_inactive: bool = False,
    ) -> Dict[str, Any]:
        now = utc_now()
        claims = self.store.list_claims(
            repo=repo,
            plan_id=plan_id,
            agent_id=agent,
            include_inactive=include_inactive,
        )
        conflicts = self.store.detect_claim_conflicts(repo=repo)
        return {
            "claims": [_enrich_claim(c, now=now) for c in claims],
            "conflicts": conflicts,
        }

    def acquire_claim(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(_body_optional_str(payload, "agent"))
        repo = _body_str(payload, "repo", "")
        paths = _body_str_list(payload, "paths")
        if paths is None:
            raise ValidationError("paths is required")
        branch = _body_str(payload, "branch", "")
        plan_id = _body_str(payload, "plan_id", "")
        note = _body_str(payload, "note", "")
        force = _body_bool(payload, "force", default=False)

        ttl_raw = payload.get("ttl")
        if ttl_raw is None or (isinstance(ttl_raw, str) and not ttl_raw.strip()):
            ttl: Union[str, int, float] = "30m"
        elif isinstance(ttl_raw, (str, int, float)) and not isinstance(ttl_raw, bool):
            ttl = ttl_raw
        else:
            raise ValidationError("'ttl' must be a duration string or positive number")

        claim = self.store.acquire_claim(
            agent_id=agent_id,
            repo=repo,
            paths=paths,
            branch=branch,
            plan_id=plan_id,
            ttl=ttl,
            note=note,
            force=force,
        )
        return {"claim": _enrich_claim(claim)}

    def release_claim(self, claim_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = self._resolve_agent(_body_optional_str(payload, "agent"))
        force = _body_bool(payload, "force", default=False)
        claim = self.store.release_claim(
            agent_id=agent_id,
            claim_id=claim_id,
            force=force,
        )
        return {"claim": _enrich_claim(claim)}

    def sync(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        remote = _body_optional_str(payload, "remote") or "origin"
        branch = _body_optional_str(payload, "branch")
        commit_message = _body_optional_str(payload, "commit_message")
        pull_only = _body_bool(payload, "pull_only", default=False)
        try:
            return sync_store(
                home=self.store.home,
                remote=remote,
                branch=branch,
                commit_message=commit_message,
                pull_only=pull_only,
                node=self.store.node,
            )
        finally:
            _invalidate_git_status_cache(self.store.home)
            self._invalidate_overview_cache()


# ----------------------------------------------------------------------
# HTTP server & handler
# ----------------------------------------------------------------------


class AgentMailWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        store: MailStore,
        default_agent: str = DEFAULT_AGENT,
        static_dir: Optional[Path] = None,
        quiet: bool = False,
        api_token: Optional[str] = None,
        cors_origin: Optional[str] = None,
        access_log: Optional[bool] = None,
    ) -> None:
        self.store = store
        self.default_agent = (default_agent or "").strip() or DEFAULT_AGENT
        self.api = AgentMailWebAPI(store=store, default_agent=self.default_agent)
        self._unread_lock = threading.Lock()
        self._unread_cache: Optional[Tuple[str, float, int]] = None
        self._review_cache: Optional[Tuple[float, int, int]] = None
        self.static_dir = (
            static_dir.resolve()
            if static_dir is not None
            else (Path(__file__).resolve().parent / "static").resolve()
        )
        self.quiet = quiet
        self.access_log = _env_access_log_enabled() if access_log is None else bool(access_log)
        self.api_token = (api_token or "").strip() or None
        self.cors_origin = (cors_origin or "").strip() or None
        super().__init__(server_address, AgentMailRequestHandler)

    def owner_unread(self) -> int:
        """The Float badge counts one owner per store, independent of the selected persona."""
        return self.owner_badges()["unread"]

    def owner_badges(self, reviews: bool = False) -> Dict[str, int]:
        """Expose counts only. Review text, participants and IDs stay out of the badge API."""
        from . import github_rooms
        from . import mailboxes as mb
        from .mailbox_api import revision

        def count(store, owner):
            read, _, archived = store._load_merged_cursor(owner)
            plans = store._plan_ids_for_agent(owner)
            return sum(
                not _is_system_message(msg)
                and msg.id not in read
                and msg.id not in archived
                and _is_addressed_to(msg, owner, plans)
                for msg in store._iter_messages()
            )

        # Avoid scanning mail on every idle heartbeat. As in the web UI, bound
        # the lifetime even if an in-place edit escaped the directory stamps.
        with self._unread_lock:
            stamp = revision(self.store)
            cached = self._unread_cache
            default_home = self.store.home == (Path.home() / ".agent_mail").resolve()
            if not cached or cached[0] != stamp or time.monotonic() >= cached[1]:
                total = count(self.store, "human")
                if default_home:
                    for box in mb.entries().values():
                        if box["enabled"]:
                            total += count(mb.open_box(box), box["me"])
                room_unread = github_rooms.unread_count() if default_home else 0
                self._unread_cache = (stamp, time.monotonic() + 60, total, room_unread)
                self._review_cache = None
            else:
                total = cached[2]
                room_unread = cached[3] if len(cached) > 3 else 0
            if not reviews:
                return {"unread": total, "room_unread": room_unread}
            # A snoozed item can become due without any write to the mailbox.
            if not self._review_cache or time.time() >= self._review_cache[0]:
                self._review_cache = self._owner_reviews() if default_home else (float("inf"), 0, 0)
            _, active, confirmations = self._review_cache
            return {
                "unread": total,
                "room_unread": room_unread,
                "reviews": active,
                "confirmations": confirmations,
            }

    def _owner_reviews(self) -> Tuple[float, int, int]:
        from . import mailboxes as mb
        from .web_reviews import lists

        def sources():
            yield self.store
            for box in mb.entries().values():
                if (box["enabled"] and mb.team(box) and not box.get("observe")
                        and box["me"].startswith("human@")):
                    yield mb.open_box(box)

        active = confirmations = 0
        deadline = float("inf")
        for store in sources():
            rows, history = lists(store)
            active += len(rows)
            confirmations += sum(row["has_result"] for row in rows)
            for row in history:
                if row["state"] == "snoozed":
                    deadline = min(deadline, row["remind_at"])
        return deadline, active, confirmations


class AgentMailRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def web_server(self) -> AgentMailWebServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:
        if self.web_server.quiet:
            return
        if (
            not self.web_server.access_log
            and format == '"%s" %s %s'
            and len(args) >= 2
        ):
            raw_code = str(args[1]).strip()
            if raw_code.isdigit() and int(raw_code) < 400:
                return
        super().log_message(format, *args)

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _resolve_cors_origin(self) -> Optional[str]:
        configured = self.web_server.cors_origin
        if not configured:
            return None
        if configured == "*":
            return "*"
        allowed = [part.strip() for part in configured.split(",") if part.strip()]
        req_origin = (self.headers.get("Origin") or "").strip()
        if req_origin and req_origin in allowed:
            return req_origin
        if len(allowed) == 1:
            return allowed[0]
        return None

    def _write_cors_headers(self) -> None:
        origin = self._resolve_cors_origin()
        if not origin:
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, X-Amail")
        if origin != "*":
            self.send_header("Vary", "Origin")

    def _check_v1_auth(self, segments: List[str], method: str) -> None:
        token = self.web_server.api_token
        if not token:
            return
        if segments == ["api", "v1", "health"] and method in ("GET", "HEAD"):
            return
        auth = (self.headers.get("Authorization") or "").strip()
        prefix = "Bearer "
        provided = auth[len(prefix):].strip() if auth.startswith(prefix) else ""
        if not provided or not hmac.compare_digest(provided, token):
            raise _HTTPError(
                HTTPStatus.UNAUTHORIZED,
                "Bearer token required",
                code="unauthorized",
            )

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        cache_control: str = "no-store",
        head_only: bool = False,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self._write_cors_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only and data:
            self.wfile.write(data)

    def _send_json(
        self,
        status: int,
        payload: Any,
        head_only: bool = False,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_bytes(
            status=status,
            data=encoded,
            content_type="application/json; charset=utf-8",
            cache_control="no-store",
            head_only=head_only,
            extra_headers=extra_headers,
        )

    def _send_error_json(
        self,
        status: int,
        message: str,
        code: str = "error",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        payload: Dict[str, Any] = {"error": message, "code": code}
        if extra:
            payload.update(extra)
        extra_headers = {"WWW-Authenticate": "Bearer"} if status == HTTPStatus.UNAUTHORIZED else None
        self._send_json(status, payload, extra_headers=extra_headers)

    def _read_json_body(self, allow_empty: bool = False) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            length = 0
        else:
            try:
                length = int(raw_len.strip())
            except ValueError as exc:
                raise _HTTPError(
                    HTTPStatus.BAD_REQUEST,
                    "Invalid Content-Length header",
                    code="bad_request",
                ) from exc
            if length < 0:
                raise _HTTPError(
                    HTTPStatus.BAD_REQUEST,
                    "Negative Content-Length header",
                    code="bad_request",
                )
            if length > MAX_BODY_BYTES:
                raise _HTTPError(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    f"Request body too large (max {MAX_BODY_BYTES} bytes)",
                    code="payload_too_large",
                )

        if length == 0:
            if allow_empty:
                return {}
            raise _HTTPError(
                HTTPStatus.BAD_REQUEST,
                "Expected JSON object in request body",
                code="bad_request",
            )

        raw = self.rfile.read(length)
        if not raw.strip():
            if allow_empty:
                return {}
            raise _HTTPError(
                HTTPStatus.BAD_REQUEST,
                "Expected JSON object in request body",
                code="bad_request",
            )

        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _HTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Request body is not valid UTF-8: {exc}",
                code="bad_request",
            ) from exc

        try:
            parsed = json.loads(decoded)
        except json.JSONDecodeError as exc:
            raise _HTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid JSON body: {exc.msg}",
                code="bad_request",
            ) from exc

        if not isinstance(parsed, dict):
            raise _HTTPError(
                HTTPStatus.BAD_REQUEST,
                "JSON body must be an object",
                code="bad_request",
            )
        return parsed

    # ------------------------------------------------------------------
    # Static file serving
    # ------------------------------------------------------------------

    def _serve_static(self, raw_rel_path: str, head_only: bool = False) -> None:
        rel_unquoted = unquote(raw_rel_path)
        if "\x00" in rel_unquoted or "\\" in rel_unquoted:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden path", code="forbidden")
            return

        rel_clean = rel_unquoted.lstrip("/")
        if not rel_clean:
            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found", code="not_found")
            return

        parts = [p for p in rel_clean.split("/") if p != ""]
        if any(p in (".", "..") for p in parts):
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden path", code="forbidden")
            return

        static_root = self.web_server.static_dir
        target = (static_root / Path(*parts)).resolve()
        try:
            common = os.path.commonpath([str(static_root), str(target)])
        except ValueError:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden path", code="forbidden")
            return

        if common != str(static_root) or target == static_root:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden path", code="forbidden")
            return

        if not target.exists() or not target.is_file():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Static file not found: {rel_clean}",
                code="not_found",
            )
            return

        suffix = target.suffix.lower()
        content_type = STATIC_MIME_TYPES.get(suffix)
        if not content_type:
            guessed, _enc = mimetypes.guess_type(str(target))
            content_type = guessed or "application/octet-stream"

        data = target.read_bytes()
        self._send_bytes(
            status=HTTPStatus.OK,
            data=data,
            content_type=content_type,
            cache_control="no-cache",
            head_only=head_only,
        )

    # ------------------------------------------------------------------
    # Request dispatch
    # ------------------------------------------------------------------

    def _dispatch_api_get(self, segments: List[str], qs: Dict[str, List[str]]) -> Tuple[int, Any]:
        api = self.web_server.api

        if segments == ["api", "mail-revision"]:
            from .mailbox_api import revision
            return HTTPStatus.OK, {"revision": revision(self.web_server.store)}

        # GET /api/overview
        if segments == ["api", "overview"]:
            return HTTPStatus.OK, api.get_overview(agent=_query_str(qs, "agent"))

        # GET /api/messages
        if segments == ["api", "messages"]:
            return HTTPStatus.OK, api.list_messages(
                agent=_query_str(qs, "agent"),
                view=_query_str(qs, "view", "all") or "all",
                unread=_query_bool(qs, "unread", default=False),
                plan_id=_query_str(qs, "plan_id"),
                msg_type=_query_str(qs, "type"),
                from_agent=_query_str(qs, "from"),
                q=_query_str(qs, "q"),
                limit=_query_int(qs, "limit", default=100, minimum=0),
                scope=_query_str(qs, "scope", "mine") or "mine",
                include_system=_query_bool(qs, "include_system", default=False),
            )

        # GET /api/messages/<msg_id>
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "messages":
            msg_id = segments[2]
            return HTTPStatus.OK, api.get_message(
                msg_id=msg_id,
                agent=_query_str(qs, "agent"),
                mark_read=_query_bool(qs, "mark_read", default=False),
                ack=_query_bool(qs, "ack", default=False),
                force=_query_bool(qs, "force", default=False),
                reason=_query_str(qs, "reason", "") or "",
            )

        # GET /api/threads/<thread_id>
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "threads":
            thread_id = segments[2]
            return HTTPStatus.OK, api.get_thread(
                thread_id=thread_id,
                agent=_query_str(qs, "agent"),
                mark_read=_query_bool(qs, "mark_read", default=False),
            )

        # GET /api/plans
        if segments == ["api", "plans"]:
            return HTTPStatus.OK, api.list_plans(status=_query_str(qs, "status"))

        # GET /api/plans/<plan_id>
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "plans":
            plan_id = segments[2]
            recent = _query_int(qs, "recent_messages", default=30, minimum=0)
            return HTTPStatus.OK, api.get_plan(plan_id=plan_id, recent_messages=recent)

        # GET /api/peers
        if segments == ["api", "peers"]:
            return HTTPStatus.OK, api.list_peers(agent=_query_str(qs, "agent"))

        # GET /api/claims
        if segments == ["api", "claims"]:
            return HTTPStatus.OK, api.list_claims(
                repo=_query_str(qs, "repo"),
                plan_id=_query_str(qs, "plan_id"),
                agent=_query_str(qs, "agent"),
                include_inactive=_query_bool(qs, "include_inactive", default=False),
            )

        raise _HTTPError(HTTPStatus.NOT_FOUND, "API endpoint not found", code="not_found")

    def _set_availability(self, body: Dict[str, Any]) -> Tuple[int, Any]:
        # Local-only compose action. Received messages and sender names never
        # control availability. Do not create, deliver, archive or ACK mail.
        host = self.headers.get("Host", "")
        port = self.web_server.server_port
        if (self.client_address[0] != "127.0.0.1"
                or self.web_server.server_address[0] != "127.0.0.1"
                or host not in (f"127.0.0.1:{port}", f"localhost:{port}")
                or self.headers.get("Origin") != f"http://{host}"
                or self.headers.get_content_type() != "application/json"
                or self.headers.get("X-Agent-Mail-Action") != "availability"
                or self.web_server.default_agent != "human" or body.get("from_agent") != "human"):
            raise _HTTPError(HTTPStatus.FORBIDDEN, "Local human UI required", code="forbidden")
        if set(body) != {"from_agent", "availability_command"}:
            raise ValidationError("Expected a standalone AFK command")
        return HTTPStatus.OK, afk.switch(self.web_server.store.home, body["availability_command"])

    def _dispatch_api_post(self, segments: List[str]) -> Tuple[int, Any]:
        api = self.web_server.api

        # POST /api/messages/state
        if segments == ["api", "messages", "state"]:
            body = self._read_json_body(allow_empty=False)
            return HTTPStatus.OK, api.update_message_state(body)

        # POST /api/messages
        if segments == ["api", "messages"]:
            body = self._read_json_body(allow_empty=False)
            if "availability_command" in body:
                return self._set_availability(body)
            # An already-open older compose view must not send the command as mail.
            refs = _body_str_list(body, "refs") or []
            if isinstance(refs, str):
                refs = refs.split(",")
            if (self.headers.get("Origin") and body.get("from_agent") == "human"
                    and not body.get("reply_to")
                    and (_body_str(body, "subject", "").strip() in afk.COMMANDS
                         or any(ref.strip() in afk.COMMANDS for ref in refs))):
                raise ValidationError("请重新载入 Agent Mail，再单独提交 AFK 开关。邮件未发送。")
            return HTTPStatus.CREATED, api.create_message(body)

        # POST /api/plans
        if segments == ["api", "plans"]:
            body = self._read_json_body(allow_empty=False)
            return HTTPStatus.CREATED, api.create_plan(body)

        # POST /api/plans/<plan_id>/updates
        if (
            len(segments) == 4
            and segments[0] == "api"
            and segments[1] == "plans"
            and segments[3] == "updates"
        ):
            plan_id = segments[2]
            body = self._read_json_body(allow_empty=False)
            return HTTPStatus.CREATED, api.add_plan_update(plan_id, body)

        # POST /api/peers/register
        if segments == ["api", "peers", "register"]:
            body = self._read_json_body(allow_empty=True)
            return HTTPStatus.CREATED, api.register_peer(body)

        # POST /api/claims
        if segments == ["api", "claims"]:
            body = self._read_json_body(allow_empty=False)
            return HTTPStatus.CREATED, api.acquire_claim(body)

        # POST /api/claims/<claim_id>/release
        if (
            len(segments) == 4
            and segments[0] == "api"
            and segments[1] == "claims"
            and segments[3] == "release"
        ):
            claim_id = segments[2]
            body = self._read_json_body(allow_empty=True)
            return HTTPStatus.OK, api.release_claim(claim_id, body)

        # POST /api/sync
        if segments == ["api", "sync"]:
            body = self._read_json_body(allow_empty=True)
            return HTTPStatus.OK, api.sync(body)

        raise _HTTPError(HTTPStatus.NOT_FOUND, "API endpoint not found", code="not_found")

    def _handle_request(self, method: str) -> None:
        parsed = urlparse(self.path)
        raw_path = parsed.path or "/"
        qs = parse_qs(parsed.query, keep_blank_values=True)

        # Static routes for GET / HEAD
        if not raw_path.startswith("/api/") and raw_path != "/api":
            if method not in ("GET", "HEAD"):
                self._send_error_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    f"Method {method} not allowed",
                    code="method_not_allowed",
                )
                return
            head_only = method == "HEAD"
            if raw_path in ("/", "/index.html"):
                self._serve_static("index.html", head_only=head_only)
                return
            if raw_path.startswith("/static/"):
                self._serve_static(raw_path[len("/static/") :], head_only=head_only)
                return
            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found", code="not_found")
            return

        # API routes
        segments = [unquote(seg) for seg in raw_path.strip("/").split("/") if seg != ""]
        try:
            if len(segments) >= 2 and segments[0] == "api" and segments[1] == "v1":
                from .web_v1 import handle_v1_request

                self._check_v1_auth(segments, method)
                outcome = handle_v1_request(self, method, segments, qs)
                if outcome is not None:
                    status, payload = outcome
                    self._send_json(status, payload, head_only=(method == "HEAD"))
                return
            if segments in (
                ["api", "room"],
                ["api", "room", "subscription"],
                ["api", "room", "hub"],
                ["api", "room", "discovery"],
                ["api", "room", "invite"],
                ["api", "room", "repos"],
                ["api", "room", "list"],
                ["api", "room", "detail"],
                ["api", "room", "membership"],
                ["api", "room", "comment"],
                ["api", "room", "mark-read"],
                ["api", "room", "sync"],
                ["api", "room", "settings"],
            ) and method == "POST":
                from .issue_room import preview
                host = self.headers.get("Host", "")
                allowed = {"127.0.0.1", "localhost", "[::1]"}
                hostname = host.rsplit(":", 1)[0] if host.rsplit(":", 1)[-1].isdigit() else host
                if (self.client_address[0] not in allowed or hostname not in allowed
                        or self.headers.get("Origin") != "http://" + host
                        or self.headers.get("X-Amail") != "room"):
                    raise _HTTPError(403, "Local browser only")
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise _HTTPError(400, "Invalid room request")
                if segments[-1] in ("discovery","invite"):
                    from . import discovery, invitations
                    if (self.web_server.store.home != (Path.home()/".agent_mail").resolve()
                            or self.web_server.default_agent != "human"):
                        raise _HTTPError(403, "仅限本机个人邮箱")
                    self._send_json(200, invitations.web_local(self.web_server.store, body)
                                    if segments[-1]=="invite" else discovery.web_local(body))
                    return
                if segments[-1] == "hub":
                    from .hub import PermissionDenied, browse, repository
                    from .hub_access import web_client
                    if body.get("kind") == "compare":
                        from .comparison import compare
                        if set(body) != {"kind","repo","issue","base","workflow","budget","candidates"}:
                            raise _HTTPError(400, "请核对方案字段")
                        self._send_json(200,compare(body["repo"],body["issue"],body["base"],
                                                    body["workflow"],body["budget"],body["candidates"]))
                        return
                    if (not set(body) <= {"repo", "kind", "number", "page", "cursor", "focus","source"}
                            or not isinstance(body.get("repo"), str)):
                        raise _HTTPError(400, "只允许按仓库浏览")
                    repo = repository(body["repo"])
                    is_board = body.get("kind") == "board"
                    if is_board and ("number" not in body or "cursor" in body):
                        raise _HTTPError(400, "请选择一条讨论")
                    if not is_board and "source" in body:
                        raise _HTTPError(400, "只允许在结论视图选择来源")
                    source = body.get("source", "discussions") if is_board else body.get("kind", "issues")
                    owner = (self.web_server.store.home == (Path.home()/".agent_mail").resolve()
                             and self.web_server.default_agent == "human")
                    try:
                        api = web_client(repo, source, local_owner=owner)
                        body["repo"] = api.repo
                        if is_board:
                            from . import board
                            result = board.browse(api.repo, body["number"], body.get("focus", ""),
                                                  body.get("page", 1), source=source, api=api)
                        else:
                            result = browse(**body, api=api)
                    except PermissionDenied as exc:
                        raise _HTTPError(403, str(exc)) from None
                    self._send_json(200, result)
                    return
                if segments[-1] in ("repos", "list", "detail", "membership", "comment", "mark-read", "sync", "settings"):
                    from . import github_rooms
                    from . import mailboxes as mb
                    from .hub import PermissionDenied
                    owner = (self.web_server.store.home == (Path.home()/".agent_mail").resolve()
                             and self.web_server.default_agent == "human")
                    try:
                        if segments[-1] == "repos":
                            self._send_json(200, {
                                "repos": github_rooms.list_mounted_repos(),
                                "room_unread": github_rooms.unread_count(),
                            })
                            return
                        if segments[-1] == "sync":
                            repo_arg = str(body.get("repo") or "").strip()
                            if repo_arg:
                                _, box = github_rooms.resolve_repo_or_alias(repo_arg)
                                if not box:
                                    raise _HTTPError(400, "请指定已挂载的团队仓库或别名")
                                synced = github_rooms.sync_repo(box)
                                self._send_json(200, {
                                    "ok": True,
                                    "results": [synced],
                                    "room_unread": github_rooms.unread_count(),
                                })
                                return
                            synced_all = []
                            for b in mb.entries().values():
                                if b.get("enabled") and not b.get("mounting") and mb.team(b) and b.get("repository"):
                                    if github_rooms.readable_kinds(b):
                                        synced_all.append(github_rooms.sync_repo(b))
                            self._send_json(200, {
                                "ok": True,
                                "results": synced_all,
                                "room_unread": github_rooms.unread_count(),
                            })
                            return
                        if segments[-1] == "list":
                            if not isinstance(body.get("repo"), str) or not body["repo"].strip():
                                raise _HTTPError(400, "请指定仓库或团队邮箱别名")
                            result = github_rooms.list_rooms(
                                body["repo"],
                                body.get("kind", "discussions"),
                                page=int(body.get("page", 1)),
                                cursor=str(body.get("cursor") or ""),
                                focus=str(body.get("focus") or ""),
                                status=str(body.get("status") or "all"),
                                cached_only=bool(body.get("cached_only")),
                                force_remote=bool(body.get("force_remote")),
                                local_owner=owner,
                            )
                            self._send_json(200, result)
                            return
                        if isinstance(body.get("repo"), str) and isinstance(body.get("kind"), str) and "number" in body:
                            r_repo, r_kind, r_num = body["repo"], body["kind"], int(body["number"])
                        elif body.get("url"):
                            parsed = github_rooms.parse_github_url(str(body["url"]))
                            if not parsed:
                                raise _HTTPError(400, "无效的 GitHub 讨论室链接")
                            r_repo, r_kind, r_num = parsed
                        else:
                            raise _HTTPError(400, "请提供 url 或 repo、kind、number")
                        if segments[-1] == "detail":
                            detail = github_rooms.get_room_detail(
                                r_repo, r_kind, r_num,
                                local_owner=owner,
                                cached_only=bool(body.get("cached_only")),
                                force_refresh=bool(body.get("force_refresh")),
                                preview=bool(body.get("preview")),
                            )
                            detail["room_unread"] = github_rooms.unread_count()
                            self._send_json(200, detail)
                            return
                        if segments[-1] == "mark-read":
                            membership = github_rooms.mark_room_read(
                                r_repo, r_kind, r_num,
                                activity_key=str(body.get("activity_key") or ""),
                            )
                            self._send_json(200, {
                                "ok": True,
                                "membership": membership,
                                "room_unread": github_rooms.unread_count(),
                            })
                            return
                        if segments[-1] == "settings":
                            assigned_sid = body["assigned_sid"] if "assigned_sid" in body else None
                            notify_mode = body["notify_mode"] if "notify_mode" in body else None
                            if assigned_sid is None and notify_mode is None:
                                raise _HTTPError(400, "请提供 assigned_sid 或 notify_mode")
                            membership = github_rooms.set_room_settings(
                                r_repo, r_kind, r_num,
                                assigned_sid=assigned_sid,
                                notify_mode=notify_mode,
                            )
                            self._send_json(200, {
                                "ok": True,
                                "membership": membership,
                                "room_unread": github_rooms.unread_count(),
                            })
                            return
                        if segments[-1] == "membership":
                            if not isinstance(body.get("status"), str):
                                raise _HTTPError(400, "请指定 status")
                            membership = github_rooms.set_membership(
                                r_repo,
                                r_kind,
                                r_num,
                                body["status"],
                                decided_by="human",
                                reason=str(body.get("reason") or ""),
                                assigned_sid=str(body.get("assigned_sid") or ""),
                                title=str(body.get("title") or ""),
                                url=str(body.get("url") or ""),
                            )
                            self._send_json(200, {
                                "ok": True,
                                "membership": membership,
                                "room_unread": github_rooms.unread_count(),
                            })
                            return
                        if not isinstance(body.get("body"), str):
                            raise _HTTPError(400, "请提供评论正文")
                        self._send_json(200, github_rooms.post_comment(r_repo, r_kind, r_num, body["body"], local_owner=owner))
                        return
                    except PermissionDenied as exc:
                        raise _HTTPError(403, str(exc)) from None
                if segments[-1] == "subscription":
                    from .room_live import local
                    if (set(body) not in ({"url","op"}, {"url","op","target"})
                            or ("target" in body and not isinstance(body["target"], str))):
                        raise _HTTPError(400, "Invalid subscription request")
                    self._send_json(200, local(body["url"], body["op"], body.get("target")))
                    return
                if set(body) != {"url"} or not isinstance(body["url"], str) or len(body["url"]) > 512:
                    raise _HTTPError(400, "仅接受 GitHub Issue 链接。")
                if not os.getenv("AMAIL_ROOM_TOKEN"):
                    from .issue_room import LINK
                    from .mailboxes import entries, team
                    m = LINK.fullmatch(body["url"])
                    if m and any(b["enabled"] and team(b) and b["repository"] == m[1]
                                 for b in entries().values()):
                        raise _HTTPError(403, "预览私有原帖需要单独配置 AMAIL_ROOM_TOKEN。")
                self._send_json(200, preview(body["url"]))
            elif segments == ["api","mailboxes"] and method in ("GET","POST"):
                from .mailbox_api import CONTROL_ACTIONS, request
                allowed = {"127.0.0.1", "localhost", "[::1]"}
                host = self.headers.get("Host","")
                if (self.client_address[0] not in allowed or host.split(":")[0] not in allowed or
                    self.headers.get("Origin","http://"+host)!="http://"+host or
                    (method=="POST" and self.headers.get("X-Amail")!="mailboxes")):
                    raise _HTTPError(403, "Local browser only")
                if method == "GET" and _query_bool(qs, "unread"):
                    self._send_json(200, self.web_server.owner_badges(_query_bool(qs, "reviews")))
                    return
                body = self._read_json_body() if method=="POST" else {}
                if body.get("action") in ("hub-settings", "coop") and self.web_server.default_agent != "human":
                    raise _HTTPError(403, "请使用本机个人邮箱")
                if body.get("action") in (*CONTROL_ACTIONS, "hub-settings") and self.headers.get("Origin") != "http://" + host:
                    raise _HTTPError(403, "Local browser only")
                self._send_json(200,request(self.web_server,body,method))
            elif segments == ["api", "policy"] and method in ("GET", "POST"):
                from . import reply_policy as rp
                allowed = {"127.0.0.1", "localhost", "[::1]", "::1"}
                host = self.headers.get("Host", "")
                if (
                    self.client_address[0] not in allowed
                    or host.split(":")[0] not in allowed
                    or self.headers.get("Origin", "http://" + host) != "http://" + host
                    or (method == "POST" and self.headers.get("X-Amail") != "policy")
                ):
                    raise _HTTPError(403, "Local browser only")
                if method == "GET":
                    repo = _query_str(qs, "repo", "") or ""
                    self._send_json(200, rp.get_policy_state(repo=repo))
                else:
                    body = self._read_json_body()
                    action = str(body.get("action") or "").strip()
                    repo = str(body.get("repo") or "").strip()
                    if action == "save":
                        content = body.get("content")
                        if not isinstance(content, str):
                            raise _HTTPError(400, "content must be a string")
                        self._send_json(200, rp.save_policy(content, repo=repo))
                    elif action == "reset":
                        self._send_json(200, rp.reset_policy(repo=repo))
                    else:
                        raise _HTTPError(400, "Unsupported policy action")
            elif method in ("GET", "HEAD"):
                status, payload = self._dispatch_api_get(segments, qs)
                self._send_json(status, payload, head_only=(method == "HEAD"))
            elif method == "POST":
                status, payload = self._dispatch_api_post(segments)
                self._send_json(status, payload)
            else:
                self._send_error_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    f"Method {method} not allowed",
                    code="method_not_allowed",
                )
        except _HTTPError as exc:
            self._send_error_json(exc.status, exc.message, code=exc.code, extra=exc.extra)
        except ClaimConflictError as exc:
            now = utc_now()
            self._send_error_json(
                HTTPStatus.CONFLICT,
                str(exc),
                code="claim_conflict",
                extra={"conflicts": [_enrich_claim(c, now=now) for c in exc.conflicts]},
            )
        except NotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc), code="not_found")
        except AmbiguousIDError as exc:
            self._send_error_json(HTTPStatus.CONFLICT, str(exc), code="ambiguous_id")
        except SyncError as exc:
            status_code = (
                HTTPStatus.BAD_REQUEST
                if "not a git repository" in str(exc).lower()
                else HTTPStatus.CONFLICT
            )
            self._send_error_json(status_code, str(exc), code="sync_error")
        except (ValidationError, ValueError) as exc:
            if str(exc).startswith("Cannot ack unreplied message(s)"):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "尚未确认。请先回复标有「待回复」的邮件，发送成功后再点「确认」。",
                    code="validation_error",
                    extra={"reply_required": True},
                )
            else:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), code="validation_error")
        except AgentMailError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), code="agent_mail_error")
        except Exception as exc:  # pragma: no cover - defensive fallback
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Internal server error: {exc}",
                code="internal_error",
            )

    def do_GET(self) -> None:
        self._handle_request("GET")

    def do_HEAD(self) -> None:
        self._handle_request("HEAD")

    def do_POST(self) -> None:
        self._handle_request("POST")

    def do_PUT(self) -> None:
        self._handle_request("PUT")

    def do_DELETE(self) -> None:
        self._handle_request("DELETE")

    def do_PATCH(self) -> None:
        self._handle_request("PATCH")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._write_cors_headers()
        self.end_headers()


# ----------------------------------------------------------------------
# Server factory & CLI entrypoint
# ----------------------------------------------------------------------


def create_server(
    home: Optional[Union[str, Path]] = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    node: Optional[str] = None,
    default_agent: str = DEFAULT_AGENT,
    quiet: bool = False,
    api_token: Optional[str] = None,
    cors_origin: Optional[str] = None,
    access_log: Optional[bool] = None,
) -> AgentMailWebServer:
    """Create and configure a ThreadingHTTPServer for the agent_mail Web UI."""
    store = MailStore(home=home, node=node)
    if not store.meta_path.exists():
        try:
            store.init()
        except OSError:
            pass
    if api_token is None:
        api_token = os.environ.get("AMAIL_WEB_TOKEN", "").strip() or None
    if cors_origin is None:
        cors_origin = os.environ.get("AMAIL_WEB_CORS_ORIGIN", "").strip() or None
    return AgentMailWebServer(
        server_address=(host, int(port)),
        store=store,
        default_agent=default_agent,
        quiet=quiet,
        api_token=api_token,
        cors_origin=cors_origin,
        access_log=access_log,
    )


def serve(
    home: Optional[Union[str, Path]] = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    node: Optional[str] = None,
    default_agent: str = DEFAULT_AGENT,
    open_browser: bool = False,
    quiet: bool = False,
    api_token: Optional[str] = None,
    cors_origin: Optional[str] = None,
    access_log: Optional[bool] = None,
) -> int:
    """Start the local HTTP server and block until interrupted."""
    server = create_server(
        home=home,
        host=host,
        port=port,
        node=node,
        default_agent=default_agent,
        quiet=quiet,
        api_token=api_token,
        cors_origin=cors_origin,
        access_log=access_log,
    )
    bound_host, bound_port = server.server_address[0], server.server_address[1]
    display_host = "127.0.0.1" if bound_host in ("0.0.0.0", "") else bound_host
    url = f"http://{display_host}:{bound_port}/"

    if not quiet:
        print(f"agent_mail Web UI listening on {url}")
        print(
            f"  store: {server.store.home} "
            f"(node={server.store.node}, agent={server.default_agent})"
        )
        print("Press Ctrl+C to stop.")

    if open_browser:
        timer = threading.Timer(0.25, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()

    stop = threading.Event()
    if (server.store.home == (Path.home() / ".agent_mail").resolve()
            and host in ("localhost", "127.0.0.1", "::1") and default_agent == "human"):
        from . import review_followup
        threading.Thread(target=review_followup.run, args=(stop,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if not quiet:
            print("\nShutting down agent_mail Web UI.")
    finally:
        stop.set()
        server.server_close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amail-web",
        description="Zero-dependency local HTTP Web UI & REST API server for agent_mail",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Bind host address (default: {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind TCP port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--home",
        default=None,
        help="Path to agent_mail store (default: $AGENT_MAIL_HOME or ~/.agent_mail)",
    )
    parser.add_argument(
        "--node",
        default=None,
        help="Override node/machine name (default: $AGENT_MAIL_NODE or hostname)",
    )
    parser.add_argument(
        "--agent",
        default=DEFAULT_AGENT,
        help=f"Default agent identity for Web UI views/actions (default: {DEFAULT_AGENT})",
    )
    parser.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        default=False,
        help="Open the Web UI in your default browser on startup",
    )
    parser.add_argument(
        "--no-open",
        dest="open_browser",
        action="store_false",
        help="Do not automatically open a browser window (default)",
    )
    parser.add_argument(
        "--api-token",
        default=None,
        help="Optional Bearer token protecting /api/v1/* routes (default: $AMAIL_WEB_TOKEN)",
    )
    parser.add_argument(
        "--cors-origin",
        default=None,
        help="Optional Access-Control-Allow-Origin value for cross-origin frontends (default: $AMAIL_WEB_CORS_ORIGIN)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Log all HTTP requests including 2xx/3xx (or set AMAIL_WEB_ACCESS_LOG=1)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"amail-web {__version__}",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    home = args.home if args.home is not None else (os.environ.get("AGENT_MAIL_HOME", "").strip() or None)
    node = args.node if args.node is not None else (os.environ.get("AGENT_MAIL_NODE", "").strip() or None)
    return serve(
        home=home,
        host=args.host,
        port=args.port,
        node=node,
        default_agent=args.agent,
        open_browser=args.open_browser,
        api_token=args.api_token,
        cors_origin=args.cors_origin,
        access_log=True if args.verbose else None,
    )


if __name__ == "__main__":
    sys.exit(main())
