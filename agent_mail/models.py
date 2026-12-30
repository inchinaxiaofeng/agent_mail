from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Tuple, Union
import unicodedata

PROTOCOL_VERSION = "0.1"

MESSAGE_TYPES: Tuple[str, ...] = (
    "plan.propose",
    "plan.update",
    "handoff",
    "review.request",
    "review.result",
    "question",
    "blocker",
    "decision",
    "status",
    "note",
)

REPLY_REQUIRED_TYPES: Tuple[str, ...] = ("question", "review.request", "blocker")

RECEIPT_RE = re.compile(
    r"(?:(?:收到|已收到|收悉|好的?|明白|了解|谢谢|多谢|ok|ack|thanks?|thankyou|gotit)[。！!,.，、]*)+",
    re.IGNORECASE,
)


def normalize_receipt_text(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def is_receipt_text(text: str) -> bool:
    """Return True only when text is empty or solely a short acknowledgment/receipt."""
    compact = normalize_receipt_text(text)
    return not compact or bool(RECEIPT_RE.fullmatch(compact))

PRIORITIES: Tuple[str, ...] = ("low", "normal", "high", "urgent")

PLAN_STATUSES: Tuple[str, ...] = ("active", "paused", "done", "archived")

CLAIM_STATUSES: Tuple[str, ...] = ("active", "released")

_DURATION_PART_RE = re.compile(r"(\d+)\s*([smhdSMHD])")
_DURATION_MULTIPLIERS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    now = utc_now()
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp string (Python 3.9 compatible)."""
    raw = (ts or "").strip()
    if not raw:
        raise ValueError("Empty timestamp")
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_duration_seconds(duration: Union[str, int, float]) -> int:
    """Parse a duration like '30m', '2h', '90s', '1h30m', or integer seconds."""
    if isinstance(duration, bool):
        raise ValueError(f"Invalid duration: {duration!r}")
    if isinstance(duration, (int, float)):
        secs = int(duration)
        if secs <= 0:
            raise ValueError(f"Duration must be positive: {duration!r}")
        return secs

    raw = str(duration).strip()
    if not raw:
        raise ValueError("Empty duration")
    if raw.isdigit():
        secs = int(raw)
        if secs <= 0:
            raise ValueError(f"Duration must be positive: {duration!r}")
        return secs

    total = 0
    pos = 0
    for match in _DURATION_PART_RE.finditer(raw):
        if match.start() != pos and raw[pos : match.start()].strip():
            raise ValueError(f"Invalid duration syntax: {duration!r}")
        amount = int(match.group(1))
        unit = match.group(2).lower()
        total += amount * _DURATION_MULTIPLIERS[unit]
        pos = match.end()

    if pos == 0 or raw[pos:].strip() or total <= 0:
        raise ValueError(f"Invalid duration: {duration!r}")
    return total


def _str_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    return [str(v) for v in value if v is not None and str(v) != ""]


def parse_recipient_address(raw: str) -> Tuple[str, Optional[str]]:
    """Parse an address like 'agy' or 'agy#ppa' into (agent_id, session_id_or_none)."""
    cleaned = (raw or "").strip()
    if "#" in cleaned:
        agent_part, session_part = cleaned.split("#", 1)
        agent_id = agent_part.strip()
        session_id = session_part.strip() or None
        return agent_id, session_id
    return cleaned, None


@dataclass
class Message:
    id: str
    type: str
    from_agent: str
    to: List[str]
    subject: str
    body: str
    created_at: str
    node: str
    thread_id: str
    cc: List[str] = field(default_factory=list)
    reply_to: Optional[str] = None
    plan_id: Optional[str] = None
    priority: str = "normal"
    expects_reply: bool = False
    repo: str = ""
    branch: str = ""
    commit: str = ""
    touched_files: List[str] = field(default_factory=list)
    refs: List[str] = field(default_factory=list)
    target_session: Optional[str] = None

    def to_frontmatter(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "from": self.from_agent,
            "to": list(self.to),
            "cc": list(self.cc),
            "subject": self.subject,
            "created_at": self.created_at,
            "node": self.node,
            "thread_id": self.thread_id,
            "reply_to": self.reply_to,
            "plan_id": self.plan_id,
            "priority": self.priority,
            "expects_reply": bool(self.expects_reply),
            "repo": self.repo,
            "branch": self.branch,
            "commit": self.commit,
            "touched_files": list(self.touched_files),
            "refs": list(self.refs),
        }
        if self.target_session:
            data["target_session"] = self.target_session
        return data

    def to_dict(self, include_body: bool = True) -> Dict[str, Any]:
        data = self.to_frontmatter()
        if include_body:
            data["body"] = self.body
        return data

    def body_preview(self, max_chars: int = 160) -> str:
        collapsed = " ".join(self.body.split())
        if len(collapsed) <= max_chars:
            return collapsed
        return collapsed[: max_chars - 1].rstrip() + "…"

    @classmethod
    def from_dict(cls, data: Dict[str, Any], body: str = "") -> "Message":
        msg_id = str(data.get("id", ""))
        from_agent = str(data.get("from", data.get("from_agent", "")))
        thread_id = str(data.get("thread_id") or msg_id)
        reply_to = data.get("reply_to")
        plan_id = data.get("plan_id")
        target_session = data.get("target_session")
        clean_target_session = (
            str(target_session).strip() if target_session and str(target_session).strip() else None
        )
        return cls(
            id=msg_id,
            type=str(data.get("type", "note")),
            from_agent=from_agent,
            to=_str_list(data.get("to")),
            cc=_str_list(data.get("cc")),
            subject=str(data.get("subject", "")),
            body=body if body != "" else str(data.get("body", "")),
            created_at=str(data.get("created_at", "")),
            node=str(data.get("node", "")),
            thread_id=thread_id,
            reply_to=str(reply_to) if reply_to else None,
            plan_id=str(plan_id) if plan_id else None,
            priority=str(data.get("priority", "normal")),
            expects_reply=bool(data.get("expects_reply", False)),
            repo=str(data.get("repo") or ""),
            branch=str(data.get("branch") or ""),
            commit=str(data.get("commit") or ""),
            touched_files=_str_list(data.get("touched_files")),
            refs=_str_list(data.get("refs")),
            target_session=clean_target_session,
        )


@dataclass
class Plan:
    id: str
    title: str
    status: str
    created_by: str
    created_at: str
    updated_at: str
    node: str
    repo: str = ""
    branch: str = ""
    participants: List[str] = field(default_factory=list)
    body: str = ""

    def to_frontmatter(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "node": self.node,
            "repo": self.repo,
            "branch": self.branch,
            "participants": list(self.participants),
        }

    def to_dict(self, include_body: bool = True) -> Dict[str, Any]:
        data = self.to_frontmatter()
        if include_body:
            data["body"] = self.body
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any], body: str = "") -> "Plan":
        return cls(
            id=str(data.get("id", "")),
            title=str(data.get("title", "")),
            status=str(data.get("status", "active")),
            created_by=str(data.get("created_by", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", data.get("created_at", ""))),
            node=str(data.get("node", "")),
            repo=str(data.get("repo") or ""),
            branch=str(data.get("branch") or ""),
            participants=_str_list(data.get("participants")),
            body=body if body != "" else str(data.get("body", "")),
        )


@dataclass
class PlanUpdate:
    id: str
    plan_id: str
    agent_id: str
    created_at: str
    node: str
    status: Optional[str] = None
    add_participants: List[str] = field(default_factory=list)
    note: str = ""

    def to_frontmatter(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "plan_id": self.plan_id,
            "agent_id": self.agent_id,
            "created_at": self.created_at,
            "node": self.node,
            "status": self.status,
            "add_participants": list(self.add_participants),
        }

    def to_dict(self) -> Dict[str, Any]:
        data = self.to_frontmatter()
        data["note"] = self.note
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any], note: str = "") -> "PlanUpdate":
        status = data.get("status")
        return cls(
            id=str(data.get("id", "")),
            plan_id=str(data.get("plan_id", "")),
            agent_id=str(data.get("agent_id", "")),
            created_at=str(data.get("created_at", "")),
            node=str(data.get("node", "")),
            status=str(status) if status else None,
            add_participants=_str_list(data.get("add_participants")),
            note=note if note != "" else str(data.get("note", "")),
        )


@dataclass
class AgentRegistration:
    agent_id: str
    node: str
    role: str = ""
    capabilities: List[str] = field(default_factory=list)
    repos: List[str] = field(default_factory=list)
    note: str = ""
    registered_at: str = ""
    last_seen_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "node": self.node,
            "role": self.role,
            "capabilities": list(self.capabilities),
            "repos": list(self.repos),
            "note": self.note,
            "registered_at": self.registered_at,
            "last_seen_at": self.last_seen_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentRegistration":
        return cls(
            agent_id=str(data.get("agent_id", "")),
            node=str(data.get("node", "")),
            role=str(data.get("role") or ""),
            capabilities=_str_list(data.get("capabilities")),
            repos=_str_list(data.get("repos")),
            note=str(data.get("note") or ""),
            registered_at=str(data.get("registered_at", "")),
            last_seen_at=str(data.get("last_seen_at", "")),
        )


@dataclass
class Claim:
    id: str
    agent_id: str
    node: str
    repo: str
    paths: List[str] = field(default_factory=list)
    branch: str = ""
    plan_id: str = ""
    note: str = ""
    created_at: str = ""
    expires_at: str = ""
    status: str = "active"
    released_at: Optional[str] = None
    released_by: Optional[str] = None

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        if not self.expires_at:
            return False
        current = now or utc_now()
        try:
            return parse_iso(self.expires_at) <= current
        except ValueError:
            return True

    def is_active(self, now: Optional[datetime] = None) -> bool:
        return self.status == "active" and not self.is_expired(now=now)

    def to_dict(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        expired = self.is_expired(now=now)
        active = self.status == "active" and not expired
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "node": self.node,
            "repo": self.repo,
            "branch": self.branch,
            "paths": list(self.paths),
            "plan_id": self.plan_id,
            "note": self.note,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "released_at": self.released_at,
            "released_by": self.released_by,
            "is_active": active,
            "is_expired": expired,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Claim":
        released_at = data.get("released_at")
        released_by = data.get("released_by")
        return cls(
            id=str(data.get("id", "")),
            agent_id=str(data.get("agent_id", "")),
            node=str(data.get("node", "")),
            repo=str(data.get("repo", "")),
            branch=str(data.get("branch") or ""),
            paths=_str_list(data.get("paths")),
            plan_id=str(data.get("plan_id") or ""),
            note=str(data.get("note") or ""),
            created_at=str(data.get("created_at", "")),
            expires_at=str(data.get("expires_at", "")),
            status=str(data.get("status", "active")),
            released_at=str(released_at) if released_at else None,
            released_by=str(released_by) if released_by else None,
        )


@dataclass
class CursorState:
    agent_id: str
    node: str
    read_ids: List[str] = field(default_factory=list)
    acked_ids: List[str] = field(default_factory=list)
    archived_ids: List[str] = field(default_factory=list)
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "node": self.node,
            "read_ids": sorted(set(self.read_ids)),
            "acked_ids": sorted(set(self.acked_ids)),
            "archived_ids": sorted(set(self.archived_ids)),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CursorState":
        return cls(
            agent_id=str(data.get("agent_id", "")),
            node=str(data.get("node", "")),
            read_ids=_str_list(data.get("read_ids")),
            acked_ids=_str_list(data.get("acked_ids")),
            archived_ids=_str_list(data.get("archived_ids")),
            updated_at=str(data.get("updated_at", "")),
        )
