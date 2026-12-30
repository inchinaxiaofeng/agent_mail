from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
import fnmatch
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

from .frontmatter import dump_frontmatter, parse_frontmatter
from .ids import default_node, generate_id, sanitize_token
from .platform_compat import atomic_write_text, quarantine_corrupt_file, read_json_strict
from .models import (
    MESSAGE_TYPES,
    PLAN_STATUSES,
    PRIORITIES,
    PROTOCOL_VERSION,
    REPLY_REQUIRED_TYPES,
    AgentRegistration,
    Claim,
    CursorState,
    Message,
    Plan,
    PlanUpdate,
    parse_duration_seconds,
    parse_recipient_address,
    utc_now,
    utc_now_iso,
)

_GLOB_CHARS = set("*?[")
_LOGGER = logging.getLogger("agent_mail.store")

_MESSAGE_CACHE_MAX_SIZE = 10_000
_MESSAGE_CACHE_LOCK = threading.Lock()
_MESSAGE_CACHE: "OrderedDict[Tuple[str, int, int, int], Message]" = OrderedDict()


def _clone_message(msg: Message) -> Message:
    """Return an isolated copy of ``msg`` so callers cannot mutate cached entries."""
    return Message(
        id=msg.id,
        type=msg.type,
        from_agent=msg.from_agent,
        to=list(msg.to),
        cc=list(msg.cc),
        subject=msg.subject,
        body=msg.body,
        created_at=msg.created_at,
        node=msg.node,
        thread_id=msg.thread_id,
        reply_to=msg.reply_to,
        plan_id=msg.plan_id,
        priority=msg.priority,
        expects_reply=msg.expects_reply,
        repo=msg.repo,
        branch=msg.branch,
        commit=msg.commit,
        touched_files=list(msg.touched_files),
        refs=list(msg.refs),
        target_session=msg.target_session,
    )


def clear_message_cache() -> None:
    """Clear the in-process parsed message file cache."""
    with _MESSAGE_CACHE_LOCK:
        _MESSAGE_CACHE.clear()


class AgentMailError(Exception):
    """Base exception for agent_mail errors."""


class ValidationError(AgentMailError):
    """Raised when input arguments or state fail validation."""


class NotFoundError(AgentMailError):
    """Raised when a requested resource ID cannot be found."""


class AmbiguousIDError(AgentMailError):
    """Raised when a short ID prefix matches multiple resources."""


class ClaimConflictError(AgentMailError):
    """Raised when acquiring a claim conflicts with another agent's active claim."""

    def __init__(self, message: str, conflicts: List[Dict[str, Any]]) -> None:
        super().__init__(message)
        self.conflicts = conflicts


def resolve_home(home: Optional[Union[str, Path]] = None) -> Path:
    if home is not None and str(home).strip():
        return Path(home).expanduser().resolve()
    env_home = os.environ.get("AGENT_MAIL_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".agent_mail").resolve()


def _normalize_list_arg(
    values: Optional[Union[str, Sequence[str]]],
    split_commas: bool = True,
) -> List[str]:
    if values is None:
        return []
    raw_items: List[str] = []
    if isinstance(values, str):
        raw_items.append(values)
    else:
        for item in values:
            if item is not None:
                raw_items.append(str(item))

    result: List[str] = []
    seen: Set[str] = set()
    for item in raw_items:
        parts = item.split(",") if split_commas else [item]
        for part in parts:
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def _recipient_matches_agent(recipient: str, agent_id: str) -> bool:
    base_agent, _session_id = parse_recipient_address(recipient)
    return base_agent == agent_id


_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def _is_standard_ulid(msg_id: str) -> bool:
    return bool(_ULID_RE.match(msg_id or ""))


def _message_is_after(candidate: Message, target: Message) -> bool:
    """Return True if ``candidate`` chronologically follows ``target``."""
    if candidate.id == target.id:
        return False
    if _is_standard_ulid(candidate.id) and _is_standard_ulid(target.id):
        if candidate.id != target.id:
            return candidate.id > target.id
    return (candidate.created_at, candidate.id) > (target.created_at, target.id)


def message_requires_reply(msg: Message, agent_id: str) -> bool:
    """Return True when ``agent_id`` owes a reply to ``msg``."""
    clean_agent = (agent_id or "").strip()
    if not clean_agent or msg.from_agent == clean_agent:
        return False
    if any(_recipient_matches_agent(r, clean_agent) for r in msg.to):
        return bool(msg.expects_reply or msg.type in REPLY_REQUIRED_TYPES)
    if any(r in ("all", "*") for r in msg.to):
        return bool(msg.expects_reply)
    if msg.expects_reply and "@" in clean_agent and "@" in msg.from_agent:
        # The signed group snapshot is authoritative even after a roster change.
        from .team import broadcast, includes
        return any(broadcast(r) and includes(r, clean_agent, msg.refs) for r in msg.to)
    return False


class _ReplyLookup:
    """Single-pass reply index for computing per-agent ``is_replied``."""

    def __init__(self, messages: Sequence[Message]) -> None:
        self._direct_replies: Dict[Tuple[str, str], Set[str]] = {}
        self._by_thread_sender: Dict[Tuple[str, str], List[Message]] = {}
        for m in messages:
            if m.reply_to:
                self._direct_replies.setdefault((m.reply_to, m.from_agent), set()).add(m.id)
                continue  # An explicit parent covers that message alone.
            tid = m.thread_id or m.id
            self._by_thread_sender.setdefault((tid, m.from_agent), []).append(m)

    def is_replied(self, msg: Message, agent_id: str) -> bool:
        clean_agent = (agent_id or "").strip()
        if not clean_agent:
            return False
        direct_ids = self._direct_replies.get((msg.id, clean_agent))
        if direct_ids and any(rid != msg.id for rid in direct_ids):
            return True
        if "@" in clean_agent:
            return False  # Signed team messages always have an explicit parent.
        tid = msg.thread_id or msg.id
        candidates = self._by_thread_sender.get((tid, clean_agent))
        if not candidates:
            return False
        return any(r.id != msg.id and _message_is_after(r, msg) for r in candidates)


def _build_reply_lookup(messages: Sequence[Message]) -> _ReplyLookup:
    return _ReplyLookup(messages)


_REPO_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]+/(.+)$")
_REPO_SCP_RE = re.compile(r"^[^@/\s]+@[^:/\s]+:(.+)$")
_WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:/")


@dataclass(frozen=True)
class RepoIdentity:
    """Canonical repository identity for alias-aware comparison."""

    name: str
    namespace: str = ""


def _normalize_repo(repo: str) -> str:
    return repo.strip().rstrip("/")


def _strip_git_suffix(value: str) -> str:
    if value.lower().endswith(".git") and len(value) > 4:
        return value[:-4]
    return value


def parse_repo_identity(repo: str) -> RepoIdentity:
    """Parse a repo name, org/repo, remote URL, or local path into ``RepoIdentity``."""
    cleaned = (repo or "").strip().replace("\\", "/")
    if not cleaned:
        return RepoIdentity(name="", namespace="")

    if cleaned.lower().startswith("file://"):
        cleaned = cleaned[7:]
        is_local_path = True
    else:
        is_local_path = cleaned.startswith(("/", "~/", "./", "../")) or bool(
            _WINDOWS_DRIVE_RE.match(cleaned)
        )

    if is_local_path:
        parts = [p for p in cleaned.rstrip("/").split("/") if p]
        if not parts:
            return RepoIdentity(name="", namespace="")
        return RepoIdentity(name=_strip_git_suffix(parts[-1]).lower(), namespace="")

    url_match = _REPO_URL_RE.match(cleaned)
    scp_match = None if url_match else _REPO_SCP_RE.match(cleaned)
    if url_match:
        path_part = url_match.group(1)
    elif scp_match:
        path_part = scp_match.group(1)
    else:
        path_part = cleaned

    parts = [p for p in path_part.strip().strip("/").split("/") if p]
    if not parts:
        return RepoIdentity(name="", namespace="")

    name = _strip_git_suffix(parts[-1]).lower()
    if len(parts) == 1:
        return RepoIdentity(name=name, namespace="")

    ns_parts = parts[:-1]
    if not url_match and not scp_match and len(ns_parts) >= 2 and "." in ns_parts[0]:
        ns_parts = ns_parts[1:]
    namespace = "/".join(p.lower() for p in ns_parts)
    return RepoIdentity(name=name, namespace=namespace)


def repos_match(repo_a: str, repo_b: str) -> bool:
    """Return True if two repo identifiers denote the same repo or a short-name alias.

    Two explicitly qualified repos with different namespaces (e.g. ``org1/app``
    vs ``org2/app``) do not match, whereas a short name or local path basename
    (``app`` or ``/work/app``) matches ``org/app``.
    """
    id_a = parse_repo_identity(repo_a)
    id_b = parse_repo_identity(repo_b)
    if not id_a.name or not id_b.name or id_a.name != id_b.name:
        return False
    if id_a.namespace and id_b.namespace:
        return id_a.namespace == id_b.namespace
    return True


def _preferred_conflict_repo(repo_a: str, repo_b: str) -> str:
    id_a = parse_repo_identity(repo_a)
    id_b = parse_repo_identity(repo_b)
    norm_a = _normalize_repo(repo_a)
    norm_b = _normalize_repo(repo_b)
    if id_a.namespace and not id_b.namespace:
        return norm_a
    if id_b.namespace and not id_a.namespace:
        return norm_b
    if not id_a.namespace and not id_b.namespace:
        if "/" not in norm_a:
            return norm_a
        if "/" not in norm_b:
            return norm_b
        return id_a.name
    return norm_a


def _normalize_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    if cleaned not in ("/", ".", "*", "**"):
        cleaned = cleaned.rstrip("/")
    return cleaned


def _has_glob(path: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in path)


def _strip_trailing_wildcard_dir(pattern: str) -> Optional[str]:
    if pattern.endswith("/**"):
        return pattern[:-3].rstrip("/")
    if pattern.endswith("/*"):
        return pattern[:-2].rstrip("/")
    return None


def _static_dir_prefix(pattern: str) -> str:
    parts = pattern.split("/")
    static: List[str] = []
    for part in parts:
        if _has_glob(part):
            break
        static.append(part)
    return "/".join(static)


def paths_overlap(path_a: str, path_b: str) -> bool:
    """Return True if two repo-relative path specs or globs can overlap."""
    a = _normalize_path(path_a)
    b = _normalize_path(path_b)
    if not a or not b:
        return False

    wildcards = {"*", "**", ".", "/"}
    if a in wildcards or b in wildcards:
        return True

    if a == b:
        return True

    # Direct directory prefix containment (e.g. 'src/auth' vs 'src/auth/login.py')
    if a.startswith(b + "/") or b.startswith(a + "/"):
        return True

    # Glob matching via fnmatch
    if _has_glob(a) and fnmatch.fnmatchcase(b, a):
        return True
    if _has_glob(b) and fnmatch.fnmatchcase(a, b):
        return True

    # Trailing '/**' or '/*' directory globs
    a_base = _strip_trailing_wildcard_dir(a)
    if a_base is not None:
        if b == a_base or b.startswith(a_base + "/"):
            return True
    b_base = _strip_trailing_wildcard_dir(b)
    if b_base is not None:
        if a == b_base or a.startswith(b_base + "/"):
            return True

    # Concrete directory vs glob inside that directory (e.g. 'src/auth' vs 'src/auth/*.py')
    if not _has_glob(a) and _has_glob(b):
        b_prefix = _static_dir_prefix(b)
        if b_prefix and (b_prefix == a or b_prefix.startswith(a + "/")):
            return True
    if not _has_glob(b) and _has_glob(a):
        a_prefix = _static_dir_prefix(a)
        if a_prefix and (a_prefix == b or a_prefix.startswith(b + "/")):
            return True

    return False


class MailStore:
    """File-backed, cross-machine conflict-free mailbox store."""

    message_requires_reply = staticmethod(message_requires_reply)

    def __init__(
        self,
        home: Optional[Union[str, Path]] = None,
        node: Optional[str] = None,
    ) -> None:
        self.home: Path = resolve_home(home)
        self.mailbox = None
        if (Path.home()/".agent_mail_stores") in self.home.parents and not isinstance(self, ExternalStore):
            raise ValidationError("Select a managed store with --mailbox")
        self.node: str = (
            sanitize_token(node, fallback=default_node()) if node else default_node()
        )
        self.meta_path: Path = self.home / ".agent_mail.json"
        self.gitignore_path: Path = self.home / ".gitignore"
        self.registry_dir: Path = self.home / "registry"
        self.plans_dir: Path = self.home / "plans"
        self.messages_dir: Path = self.home / "messages"
        self.cursors_dir: Path = self.home / "cursors"
        self.claims_dir: Path = self.home / "claims"
        self.tmp_dir: Path = self.home / "tmp"

    # ------------------------------------------------------------------
    # Low-level atomic storage helpers
    # ------------------------------------------------------------------

    def _atomic_write_text(self, target: Path, content: str) -> None:
        atomic_write_text(target, content, tmp_dir=self.tmp_dir, newline="\n")

    def _atomic_write_json(self, target: Path, data: Dict[str, Any]) -> None:
        rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        self._atomic_write_text(target, rendered)

    def _read_json(self, path: Path) -> Dict[str, Any]:
        if not path.exists():
            raise FileNotFoundError(str(path))
        return read_json_strict(path, error_cls=ValidationError, expected_type=dict)

    def require_internal_home(self) -> None:
        """A raw Git checkout must never become an unsigned external writer."""
        if self.meta_path.exists() and self._read_json(self.meta_path).get("external"):
            raise ValidationError(
                "这是外部邮箱仓，不能用作普通邮箱目录。请用 amail mailbox list 查别名，"
                "用 amail --mailbox ALIAS send 发信或 amail --mailbox ALIAS sync 同步。"
            )

    def _ensure_initialized(self) -> None:
        if not self.meta_path.exists():
            self.init()

    # ------------------------------------------------------------------
    # Store lifecycle
    # ------------------------------------------------------------------

    def init(self) -> Dict[str, Any]:
        """Initialize store directory structure, metadata, and .gitignore (idempotent)."""
        if not isinstance(self, ExternalStore):
            self.require_internal_home()
        for directory in (
            self.home,
            self.registry_dir,
            self.plans_dir,
            self.messages_dir,
            self.cursors_dir,
            self.claims_dir,
            self.tmp_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        created = False
        if self.meta_path.exists():
            meta = self._read_json(self.meta_path)
        else:
            created = True
            meta = {
                "protocol_version": PROTOCOL_VERSION,
                "store_id": generate_id(),
                "created_at": utc_now_iso(),
            }
            self._atomic_write_json(self.meta_path, meta)

        required_ignores = ["tmp/", "*.tmp", "*.local.json"]
        existing_lines: List[str] = []
        if self.gitignore_path.exists():
            existing_lines = self.gitignore_path.read_text(encoding="utf-8").splitlines()
        missing = [line for line in required_ignores if line not in existing_lines]
        if missing or not self.gitignore_path.exists():
            updated_lines = existing_lines + missing
            self._atomic_write_text(self.gitignore_path, "\n".join(updated_lines) + "\n")

        return {
            "home": str(self.home),
            "node": self.node,
            "created": created,
            "protocol_version": meta.get("protocol_version", PROTOCOL_VERSION),
            "store_id": meta.get("store_id", ""),
            "created_at": meta.get("created_at", ""),
        }

    # ------------------------------------------------------------------
    # Agent registry
    # ------------------------------------------------------------------

    def _validate_agent_id(self, agent_id: str, field_name: str = "agent_id") -> str:
        cleaned = (agent_id or "").strip()
        if not cleaned:
            raise ValidationError(f"{field_name} must be non-empty")
        if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValidationError(f"Invalid {field_name}: {agent_id!r}")
        return cleaned

    def register_agent(
        self,
        agent_id: str,
        role: str = "",
        capabilities: Optional[Union[str, Sequence[str]]] = None,
        note: str = "",
        repos: Optional[Union[str, Sequence[str]]] = None,
    ) -> Dict[str, Any]:
        """Register or update this agent's presence on the current node."""
        self._ensure_initialized()
        clean_agent = self._validate_agent_id(agent_id)
        safe_agent = sanitize_token(clean_agent)
        safe_node = sanitize_token(self.node, fallback="local")
        target = self.registry_dir / f"{safe_agent}__{safe_node}.json"

        now = utc_now_iso()
        registered_at = now
        if target.exists():
            try:
                existing = AgentRegistration.from_dict(self._read_json(target))
                if existing.registered_at:
                    registered_at = existing.registered_at
            except Exception:
                pass

        reg = AgentRegistration(
            agent_id=clean_agent,
            node=self.node,
            role=(role or "").strip(),
            capabilities=_normalize_list_arg(capabilities),
            repos=[_normalize_repo(r) for r in _normalize_list_arg(repos)],
            note=(note or "").strip(),
            registered_at=registered_at,
            last_seen_at=now,
        )
        self._atomic_write_json(target, reg.to_dict())
        return reg.to_dict()

    def list_peers(self, agent_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List all registered agent-node presence records."""
        if not self.registry_dir.exists():
            return []
        peers: List[Dict[str, Any]] = []
        filter_id = agent_id.strip() if agent_id else None
        for path in sorted(self.registry_dir.glob("*.json")):
            try:
                reg = AgentRegistration.from_dict(self._read_json(path))
            except Exception:
                continue
            if filter_id and reg.agent_id != filter_id:
                continue
            peers.append(reg.to_dict())
        peers.sort(key=lambda p: (p.get("agent_id", ""), p.get("node", "")))
        return peers

    # ------------------------------------------------------------------
    # Plans (conflict-free base plan + append-only updates)
    # ------------------------------------------------------------------

    def _validate_plan_id(self, plan_id: str) -> str:
        raw = (plan_id or "").strip()
        if not raw:
            raise ValidationError("plan_id must be non-empty")
        safe = sanitize_token(raw, fallback="", max_len=80, allow_dots=False)
        if not safe or safe != raw.lower():
            # Allow user-provided safe slug; enforce filesystem safety
            if "/" in raw or "\\" in raw or ".." in raw or " " in raw:
                raise ValidationError(
                    f"Invalid plan_id {plan_id!r}: use letters, digits, '-' or '_'"
                )
            return safe or sanitize_token(raw)
        return safe

    def _plan_dir(self, plan_id: str) -> Path:
        return self.plans_dir / plan_id

    def _load_plan_state(self, plan_id: str) -> Tuple[Plan, List[PlanUpdate], Dict[str, Any]]:
        plan_file = self._plan_dir(plan_id) / "plan.md"
        if not plan_file.exists():
            raise NotFoundError(f"Plan not found: {plan_id}")

        meta, body = parse_frontmatter(plan_file.read_text(encoding="utf-8"))
        plan = Plan.from_dict(meta, body=body)
        if not plan.id:
            plan.id = plan_id

        updates_dir = self._plan_dir(plan_id) / "updates"
        updates: List[PlanUpdate] = []
        if updates_dir.exists():
            for up_file in sorted(updates_dir.glob("*.md")):
                try:
                    up_meta, up_body = parse_frontmatter(up_file.read_text(encoding="utf-8"))
                    updates.append(PlanUpdate.from_dict(up_meta, note=up_body.strip()))
                except Exception:
                    continue

        updates.sort(key=lambda u: (u.id, u.created_at))

        effective_status = plan.status
        participants: List[str] = list(plan.participants)
        if plan.created_by and plan.created_by not in participants:
            participants.insert(0, plan.created_by)
        updated_at = plan.updated_at or plan.created_at

        for upd in updates:
            if upd.status:
                effective_status = upd.status
            for participant in upd.add_participants:
                if participant and participant not in participants:
                    participants.append(participant)
            if upd.created_at and upd.created_at > updated_at:
                updated_at = upd.created_at

        derived = {
            "status": effective_status,
            "participants": participants,
            "updated_at": updated_at,
            "update_count": len(updates),
        }
        return plan, updates, derived

    def create_plan(
        self,
        plan_id: Optional[str],
        title: str,
        created_by: str,
        body: str = "",
        repo: str = "",
        branch: str = "",
        participants: Optional[Union[str, Sequence[str]]] = None,
        status: str = "active",
    ) -> Dict[str, Any]:
        """Create a new shared plan under plans/<plan_id>/plan.md."""
        self._ensure_initialized()
        clean_creator = self._validate_agent_id(created_by, field_name="created_by")
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValidationError("Plan title must be non-empty")
        if status not in PLAN_STATUSES:
            raise ValidationError(
                f"Invalid plan status {status!r}; expected one of {PLAN_STATUSES}"
            )

        resolved_id = (
            self._validate_plan_id(plan_id)
            if plan_id and str(plan_id).strip()
            else sanitize_token(clean_title, fallback=generate_id().lower(), max_len=48)
        )
        plan_dir = self._plan_dir(resolved_id)
        plan_file = plan_dir / "plan.md"
        if plan_file.exists():
            raise ValidationError(f"Plan already exists: {resolved_id}")

        part_list = _normalize_list_arg(participants)
        if clean_creator not in part_list:
            part_list.insert(0, clean_creator)

        now = utc_now_iso()
        plan = Plan(
            id=resolved_id,
            title=clean_title,
            status=status,
            created_by=clean_creator,
            created_at=now,
            updated_at=now,
            node=self.node,
            repo=_normalize_repo(repo) if repo else "",
            branch=(branch or "").strip(),
            participants=part_list,
            body=body or "",
        )
        (plan_dir / "updates").mkdir(parents=True, exist_ok=True)
        self._atomic_write_text(
            plan_file,
            dump_frontmatter(plan.to_frontmatter(), plan.body),
        )
        result = plan.to_dict(include_body=True)
        result["update_count"] = 0
        return result

    def list_plans(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """List plans with derived effective status and participants."""
        if status is not None and status not in PLAN_STATUSES:
            raise ValidationError(
                f"Invalid plan status {status!r}; expected one of {PLAN_STATUSES}"
            )
        if not self.plans_dir.exists():
            return []

        results: List[Dict[str, Any]] = []
        for entry in sorted(self.plans_dir.iterdir()):
            if not entry.is_dir() or not (entry / "plan.md").exists():
                continue
            try:
                plan, _updates, derived = self._load_plan_state(entry.name)
            except Exception:
                continue
            if status and derived["status"] != status:
                continue
            summary = plan.to_dict(include_body=False)
            summary["status"] = derived["status"]
            summary["participants"] = derived["participants"]
            summary["updated_at"] = derived["updated_at"]
            summary["update_count"] = derived["update_count"]
            results.append(summary)

        results.sort(key=lambda p: p.get("updated_at", ""), reverse=True)
        return results

    def update_plan(
        self,
        plan_id: str,
        agent_id: str,
        note: str = "",
        status: Optional[str] = None,
        add_participants: Optional[Union[str, Sequence[str]]] = None,
    ) -> Dict[str, Any]:
        """Append a conflict-free plan update under plans/<plan_id>/updates/."""
        self._ensure_initialized()
        clean_agent = self._validate_agent_id(agent_id)
        if status is not None and status not in PLAN_STATUSES:
            raise ValidationError(
                f"Invalid plan status {status!r}; expected one of {PLAN_STATUSES}"
            )

        # Ensure plan exists
        self._load_plan_state(plan_id)

        added = _normalize_list_arg(add_participants)
        clean_note = (note or "").strip()
        if not clean_note and status is None and not added:
            raise ValidationError(
                "Plan update must provide at least one of note, status, or add_participants"
            )

        update_id = generate_id()
        update = PlanUpdate(
            id=update_id,
            plan_id=plan_id,
            agent_id=clean_agent,
            created_at=utc_now_iso(),
            node=self.node,
            status=status,
            add_participants=added,
            note=clean_note,
        )
        safe_agent = sanitize_token(clean_agent)
        target = self._plan_dir(plan_id) / "updates" / f"{update_id}_{safe_agent}.md"
        self._atomic_write_text(
            target,
            dump_frontmatter(update.to_frontmatter(), update.note),
        )

        _plan, _updates, derived = self._load_plan_state(plan_id)
        result = update.to_dict()
        result["effective_status"] = derived["status"]
        result["effective_participants"] = derived["participants"]
        return result

    def get_plan(self, plan_id: str, recent_messages: int = 10) -> Dict[str, Any]:
        """Return full plan state, updates, active claims, and recent linked messages."""
        plan, updates, derived = self._load_plan_state(plan_id)
        result = plan.to_dict(include_body=True)
        result["base_status"] = plan.status
        result["status"] = derived["status"]
        result["participants"] = derived["participants"]
        result["updated_at"] = derived["updated_at"]
        result["updates"] = [u.to_dict() for u in updates]
        result["active_claims"] = self.list_claims(plan_id=plan.id, include_inactive=False)

        linked: List[Dict[str, Any]] = []
        if recent_messages > 0:
            for msg in self._iter_messages(reverse=True):
                if msg.plan_id == plan.id:
                    linked.append(self._message_summary(msg))
                    if len(linked) >= recent_messages:
                        break
        result["recent_messages"] = linked
        return result

    def _plan_ids_for_agent(self, agent_id: str) -> Set[str]:
        matched: Set[str] = set()
        if not self.plans_dir.exists():
            return matched
        for entry in self.plans_dir.iterdir():
            if not entry.is_dir() or not (entry / "plan.md").exists():
                continue
            try:
                plan, _updates, derived = self._load_plan_state(entry.name)
            except Exception:
                continue
            if agent_id in derived["participants"]:
                matched.add(plan.id)
        return matched

    # ------------------------------------------------------------------
    # Cursors (CRDT grow-only sets, one file per agent per node)
    # ------------------------------------------------------------------

    def _cursor_token(self, agent_id):
        # Keep account separators distinct from hyphens in agent names.
        if self.mailbox and "@" in agent_id:
            return "team-" + agent_id.encode().hex()
        return sanitize_token(agent_id)

    def _cursor_path(self, agent_id: str, node: Optional[str] = None) -> Path:
        safe_agent = self._cursor_token(agent_id)
        safe_node = sanitize_token(node or self.node, fallback="local")
        return self.cursors_dir / f"{safe_agent}__{safe_node}.json"

    def _load_merged_cursor(self, agent_id: str) -> Tuple[Set[str], Set[str], Set[str]]:
        read_ids: Set[str] = set()
        acked_ids: Set[str] = set()
        archived_ids: Set[str] = set()
        if not self.cursors_dir.exists():
            return read_ids, acked_ids, archived_ids

        safe_agent = self._cursor_token(agent_id)
        for path in self.cursors_dir.glob(f"{safe_agent}__*.json"):
            try:
                state = CursorState.from_dict(self._read_json(path))
            except Exception:
                continue
            if state.agent_id and state.agent_id != agent_id and sanitize_token(state.agent_id) != safe_agent:
                continue
            read_ids.update(state.read_ids)
            acked_ids.update(state.acked_ids)
            archived_ids.update(state.archived_ids)

        # Acking always implies read in merged state
        read_ids.update(acked_ids)
        return read_ids, acked_ids, archived_ids

    def mark_messages(
        self,
        agent_id: str,
        msg_ids: Union[str, Sequence[str]],
        read: bool = True,
        ack: bool = False,
        archive: bool = False,
        force: bool = False,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Update this node's CRDT cursor file for agent_id (never touches other nodes)."""
        self._ensure_initialized()
        clean_agent = self._validate_agent_id(agent_id)
        raw_ids = _normalize_list_arg(msg_ids)
        if not raw_ids:
            raise ValidationError("At least one message ID is required")

        resolved_ids: List[str] = []
        resolved_msgs: List[Message] = []
        for raw_id in raw_ids:
            msg, _path = self._resolve_message(raw_id)
            if msg.id not in resolved_ids:
                resolved_ids.append(msg.id)
                resolved_msgs.append(msg)

        if ack and not force:
            all_messages = list(self._iter_messages(reverse=False))
            reply_lookup = _build_reply_lookup(all_messages)
            blocked: List[Tuple[str, str]] = []
            for msg in resolved_msgs:
                if message_requires_reply(msg, clean_agent) and not reply_lookup.is_replied(
                    msg, clean_agent
                ):
                    why_parts: List[str] = []
                    if msg.expects_reply:
                        why_parts.append("expects_reply=true")
                    if msg.type in REPLY_REQUIRED_TYPES:
                        why_parts.append(f"type={msg.type}")
                    blocked.append((msg.id, ", ".join(why_parts) or "reply_required"))
            if blocked:
                sample_id = blocked[0][0]
                listed = "; ".join(f"{mid} ({why})" for mid, why in blocked)
                raise ValidationError(
                    f"Cannot ack unreplied message(s) for {clean_agent}: {listed}. "
                    f"Reply first via `amail reply {sample_id} --from {clean_agent} --ack` "
                    f"or `mail_send(reply_to={sample_id!r}, ack_reply_to=true)`, "
                    f'or pass `--force --reason "..."` to bypass.'
                )

        from .sync import _file_lock

        # Serialize the entire read/merge/write, including ACKs inside a send
        # that already holds the mailbox's sync lock.
        with _file_lock(self.tmp_dir / "cursor.lock"):
            state = self._merge_cursor(clean_agent, resolved_ids, read, ack, archive)
        result: Dict[str, Any] = {
            "agent_id": clean_agent,
            "node": self.node,
            "updated_ids": resolved_ids,
            "read": bool(read or ack),
            "ack": bool(ack),
            "archive": bool(archive),
            "updated_at": state.updated_at,
        }
        if force:
            result["forced"] = True
            clean_reason = (reason or "").strip()
            if clean_reason:
                result["reason"] = clean_reason
        return result

    def _merge_cursor(
        self, clean_agent: str, resolved_ids: List[str], read: bool, ack: bool, archive: bool
    ) -> CursorState:
        cursor_file = self._cursor_path(clean_agent)
        if cursor_file.exists():
            try:
                state = CursorState.from_dict(self._read_json(cursor_file))
                state.agent_id = clean_agent
                state.node = self.node
            except (ValidationError, ValueError, TypeError) as exc:
                quarantine_corrupt_file(cursor_file, logger=_LOGGER)
                _LOGGER.warning("Rebuilding corrupt cursor file %s: %s", cursor_file, exc)
                state = CursorState(agent_id=clean_agent, node=self.node)
        else:
            state = CursorState(agent_id=clean_agent, node=self.node)

        read_set = set(state.read_ids)
        acked_set = set(state.acked_ids)
        archived_set = set(state.archived_ids)

        for mid in resolved_ids:
            if read or ack:
                read_set.add(mid)
            if ack:
                acked_set.add(mid)
            if archive:
                archived_set.add(mid)

        state.read_ids = sorted(read_set)
        state.acked_ids = sorted(acked_set)
        state.archived_ids = sorted(archived_set)
        state.updated_at = utc_now_iso()

        self._atomic_write_json(cursor_file, state.to_dict())
        return state

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------

    def _load_message_file(self, path: Path) -> Message:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size, st.st_ino)
        with _MESSAGE_CACHE_LOCK:
            cached = _MESSAGE_CACHE.get(key)
            if cached is not None:
                _MESSAGE_CACHE.move_to_end(key)
                return _clone_message(cached)
        meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        msg = Message.from_dict(meta, body=body)
        with _MESSAGE_CACHE_LOCK:
            _MESSAGE_CACHE[key] = msg
            _MESSAGE_CACHE.move_to_end(key)
            while len(_MESSAGE_CACHE) > _MESSAGE_CACHE_MAX_SIZE:
                _MESSAGE_CACHE.popitem(last=False)
        return _clone_message(msg)

    def _iter_messages(self, reverse: bool = False) -> Iterable[Message]:
        for msg, _ in self._iter_message_files(reverse):
            yield msg

    def _iter_message_files(
        self, reverse: bool = False, requested: Optional[Set[str]] = None
    ) -> Iterable[Tuple[Message, Path]]:
        if not self.messages_dir.exists():
            return
        paths = sorted(self.messages_dir.glob("*.md"), reverse=reverse)
        for path in paths:
            if requested and path.is_symlink():
                if path.name.split("_", 1)[0].upper() in requested:
                    raise ValidationError("Cannot batch read a linked message")
                continue
            try:
                msg = self._load_message_file(path)
            except Exception:
                if requested and path.name.split("_", 1)[0].upper() in requested:
                    raise ValidationError("Cannot parse a requested message") from None
                continue
            yield msg, path

    def _resolve_message(self, msg_id: str) -> Tuple[Message, Path]:
        query = (msg_id or "").strip()
        if not query:
            raise ValidationError("msg_id must be non-empty")
        if not self.messages_dir.exists():
            raise NotFoundError(f"Message not found: {query}")

        query_upper = query.upper()
        matches: List[Path] = []
        for path in sorted(self.messages_dir.glob("*.md")):
            stem_id = path.name.split("_", 1)[0]
            if stem_id == query or stem_id.upper() == query_upper:
                return self._load_message_file(path), path
            if stem_id.upper().startswith(query_upper):
                matches.append(path)

        if not matches:
            raise NotFoundError(f"Message not found: {query}")
        if len(matches) > 1:
            ids = [p.name.split("_", 1)[0] for p in matches[:5]]
            raise AmbiguousIDError(
                f"Ambiguous message ID prefix {query!r}; matches: {', '.join(ids)}"
            )
        return self._load_message_file(matches[0]), matches[0]

    def _message_summary(
        self,
        msg: Message,
        is_read: Optional[bool] = None,
        is_acked: Optional[bool] = None,
        is_archived: Optional[bool] = None,
        is_replied: Optional[bool] = None,
        needs_reply: Optional[bool] = None,
        include_body: bool = False,
        agent_id: Optional[str] = None,
        reply_lookup: Optional[_ReplyLookup] = None,
    ) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            "id": msg.id,
            "type": msg.type,
            "from": msg.from_agent,
            "to": list(msg.to),
            "cc": list(msg.cc),
            "subject": msg.subject,
            "created_at": msg.created_at,
            "node": msg.node,
            "thread_id": msg.thread_id,
            "reply_to": msg.reply_to,
            "plan_id": msg.plan_id,
            "priority": msg.priority,
            "expects_reply": msg.expects_reply,
            "body_preview": msg.body_preview(),
        }
        if msg.repo:
            summary["repo"] = msg.repo
        if msg.branch:
            summary["branch"] = msg.branch
        if msg.commit:
            summary["commit"] = msg.commit
        if msg.touched_files:
            summary["touched_files"] = list(msg.touched_files)
        if msg.target_session:
            summary["target_session"] = msg.target_session
        if msg.refs:
            summary["refs"] = list(msg.refs)
            if "amail:directory:v1" in msg.refs:
                from .team import format_directory_summary

                summary["is_system"] = True
                dir_preview = format_directory_summary(msg)
                if dir_preview:
                    summary["body_preview"] = dir_preview
        if is_read is not None:
            summary["is_read"] = is_read
        if is_acked is not None:
            summary["is_acked"] = is_acked
        if is_archived is not None:
            summary["is_archived"] = is_archived
        if agent_id and (is_replied is None or needs_reply is None):
            clean_agent = self._validate_agent_id(agent_id)
            lookup = reply_lookup or _build_reply_lookup(list(self._iter_messages(reverse=False)))
            computed_replied = lookup.is_replied(msg, clean_agent)
            if is_replied is None:
                is_replied = computed_replied
            if needs_reply is None:
                needs_reply = message_requires_reply(msg, clean_agent) and not computed_replied
        if is_replied is not None:
            summary["is_replied"] = is_replied
        if needs_reply is not None:
            summary["needs_reply"] = needs_reply
        if include_body:
            summary["body"] = msg.body
        return summary

    def send_message(
        self,
        from_agent: str,
        to: Optional[Union[str, Sequence[str]]],
        subject: str,
        body: str,
        msg_type: str = "note",
        cc: Optional[Union[str, Sequence[str]]] = None,
        plan_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        reply_to: Optional[str] = None,
        priority: str = "normal",
        expects_reply: bool = False,
        repo: str = "",
        branch: str = "",
        commit: str = "",
        touched_files: Optional[Union[str, Sequence[str]]] = None,
        refs: Optional[Union[str, Sequence[str]]] = None,
        target_session: Optional[str] = None,
        ack_reply_to: bool = False,
        *,
        _defer: bool = False,
    ) -> Dict[str, Any]:
        """Write an immutable append-only message into messages/."""
        if not self.mailbox:
            self.require_internal_home()
        self._ensure_initialized()
        clean_from = self._validate_agent_id(from_agent, field_name="from_agent")
        to_list = _normalize_list_arg(to)
        cc_list = _normalize_list_arg(cc)
        # Normalize explicit input before signing. Never reinterpret stored
        # messages or expand an implicitly inherited reply address.
        if "@all" in to_list or "@all" in cc_list:
            if reply_to:
                raise ValidationError("Do not use @all in a reply. Choose a recipient explicitly.")
            if not self.mailbox:
                to_list = list(dict.fromkeys("all" if r == "@all" else r for r in to_list))
                cc_list = list(dict.fromkeys("all" if r == "@all" else r for r in cc_list))
            elif to_list == ["@all"]:
                from .mailboxes import team
                if team(self.mailbox):
                    to_list = ["all@all"]

        if (body or "").strip() == "-":
            raise ValidationError(
                "Message body cannot be literal '-'; did you mean '--body-file -' to read from stdin?"
            )
        if msg_type not in MESSAGE_TYPES:
            raise ValidationError(
                f"Invalid msg_type {msg_type!r}; expected one of {MESSAGE_TYPES}"
            )
        if priority not in PRIORITIES:
            raise ValidationError(
                f"Invalid priority {priority!r}; expected one of {PRIORITIES}"
            )

        resolved_reply_to: Optional[str] = None
        resolved_thread_id = (thread_id or "").strip() or None
        resolved_plan_id = (plan_id or "").strip() or None
        resolved_subject = (subject or "").strip()
        resolved_target_session = (target_session or "").strip() or None

        if reply_to and str(reply_to).strip():
            parent, _parent_path = self._resolve_message(str(reply_to))
            resolved_reply_to = parent.id
            if not resolved_thread_id:
                resolved_thread_id = parent.thread_id or parent.id
            if not resolved_plan_id and parent.plan_id:
                resolved_plan_id = parent.plan_id
            if not resolved_subject:
                if parent.subject.lower().startswith("re:"):
                    resolved_subject = parent.subject
                else:
                    resolved_subject = f"Re: {parent.subject}"
            if not to_list:
                if parent.from_agent == "@all":
                    raise ValidationError("Invalid reply address. Choose a recipient explicitly.")
                to_list = [parent.from_agent]

        if not to_list:
            raise ValidationError("At least one recipient in 'to' is required")
        if not resolved_subject:
            raise ValidationError("Message subject must be non-empty")

        msg_id = generate_id()
        if not resolved_thread_id:
            resolved_thread_id = msg_id

        msg = Message(
            id=msg_id,
            type=msg_type,
            from_agent=clean_from,
            to=to_list,
            cc=cc_list,
            subject=resolved_subject,
            body=body or "",
            created_at=utc_now_iso(),
            node=self.node,
            thread_id=resolved_thread_id,
            reply_to=resolved_reply_to,
            plan_id=resolved_plan_id,
            priority=priority,
            expects_reply=bool(expects_reply),
            repo=_normalize_repo(repo) if repo else "",
            branch=(branch or "").strip(),
            commit=(commit or "").strip(),
            touched_files=_normalize_list_arg(touched_files, split_commas=True),
            refs=_normalize_list_arg(refs, split_commas=True),
            target_session=resolved_target_session,
        )

        from .mailboxes import validate_outgoing
        if _defer:
            from .publish import Draft
            return Draft(self, msg, ack_reply_to)
        validate_outgoing(self, msg)
        return self._save_message(msg, ack_reply_to)

    def _message_path(self, msg):
        return self.messages_dir / f"{msg.id}_{sanitize_token(msg.from_agent)}_{sanitize_token(msg.type)}.md"

    def _save_message(self, msg, ack_reply_to):
        clean_from, resolved_reply_to = msg.from_agent, msg.reply_to
        target = self._message_path(msg)
        self._write_message(target, dump_frontmatter(msg.to_frontmatter(), msg.body))
        result = msg.to_dict(include_body=True)
        if ack_reply_to and resolved_reply_to:
            try:
                self.mark_messages(clean_from, [resolved_reply_to], read=True, ack=True)
            except (AgentMailError, OSError, ValueError) as exc:
                # The immutable reply already exists. Retrying the entire send would duplicate it.
                result["ack_error"] = type(exc).__name__
                result["next"] = "Reply saved. Retry only the parent ACK."
            else:
                result["acked_reply_to"] = resolved_reply_to
        return result

    def _write_message(self, target: Path, content: str) -> None:
        self._atomic_write_text(target, content)

    def _resolved_reviews(self, agent_id, messages):
        if not (self.tmp_dir / "review-decisions").is_dir():
            return set()
        from .web_reviews import resolved_ids

        return resolved_ids(self, agent_id, messages)

    def list_inbox(
        self,
        agent_id: str,
        unread_only: bool = False,
        plan_id: Optional[str] = None,
        msg_type: Optional[str] = None,
        from_agent: Optional[str] = None,
        thread_id: Optional[str] = None,
        limit: int = 30,
        include_sent: bool = False,
        include_archived: bool = False,
        include_body: bool = False,
        unacked_only: bool = False,
        unreplied_only: bool = False,
        include_system: bool = False,
    ) -> List[Dict[str, Any]]:
        """List messages addressed to agent_id (newest-first, compact summary)."""
        from .team import is_directory_message

        clean_agent = self._validate_agent_id(agent_id)
        if msg_type is not None and msg_type not in MESSAGE_TYPES:
            raise ValidationError(
                f"Invalid msg_type {msg_type!r}; expected one of {MESSAGE_TYPES}"
            )

        read_ids, acked_ids, archived_ids = self._load_merged_cursor(clean_agent)
        agent_plans: Optional[Set[str]] = None

        all_messages = list(self._iter_messages(reverse=True))
        reply_lookup = _build_reply_lookup(all_messages)

        resolved = self._resolved_reviews(clean_agent, all_messages)
        thread_prefix = thread_id.strip().upper() if thread_id else None
        results: List[Dict[str, Any]] = []

        for msg in all_messages:
            if not include_system and is_directory_message(msg):
                continue
            if plan_id and msg.plan_id != plan_id:
                continue
            if msg_type and msg.type != msg_type:
                continue
            if from_agent and msg.from_agent != from_agent:
                continue
            if thread_prefix and not (
                msg.thread_id.upper() == thread_prefix
                or msg.thread_id.upper().startswith(thread_prefix)
                or msg.id.upper() == thread_prefix
            ):
                continue

            all_recipients = set(msg.to) | set(msg.cc)
            explicit_in_to = any(_recipient_matches_agent(r, clean_agent) for r in msg.to)
            addressed_directly = any(
                _recipient_matches_agent(r, clean_agent) for r in all_recipients
            )
            is_broadcast = "all" in all_recipients or "*" in all_recipients
            if self.mailbox and "@" in clean_agent:
                from .team import includes
                is_broadcast = any(includes(r, clean_agent, msg.refs) for r in msg.to)

            if msg.from_agent == clean_agent:
                # Keep sent messages out of sender's inbox/unread unless explicitly in `to`
                if not explicit_in_to and not include_sent:
                    continue
                is_read = (msg.id in read_ids) if explicit_in_to else True
            else:
                if not (addressed_directly or is_broadcast):
                    is_plan_addressed = False
                    if any(r == "@plan" or r.startswith("@plan:") for r in all_recipients):
                        if agent_plans is None:
                            agent_plans = self._plan_ids_for_agent(clean_agent)
                        is_plan_addressed = any(
                            (r.startswith("@plan:") and r[6:] in agent_plans)
                            or (r == "@plan" and bool(msg.plan_id) and msg.plan_id in agent_plans)
                            for r in all_recipients
                        )
                    if not is_plan_addressed:
                        continue
                is_read = msg.id in read_ids

            is_acked = msg.id in acked_ids
            is_archived = msg.id in archived_ids
            is_replied = reply_lookup.is_replied(msg, clean_agent)
            needs_reply = msg.id not in resolved and message_requires_reply(msg, clean_agent) and not is_replied

            if is_archived and not include_archived:
                continue
            if unread_only and is_read:
                continue
            if unacked_only and is_acked:
                continue
            if unreplied_only and not needs_reply:
                continue

            results.append(
                self._message_summary(
                    msg,
                    is_read=is_read,
                    is_acked=is_acked,
                    is_archived=is_archived,
                    is_replied=is_replied,
                    needs_reply=needs_reply,
                    include_body=include_body,
                )
            )
            if limit and limit > 0 and len(results) >= limit:
                break

        return results

    def read_message(
        self,
        msg_id: str,
        agent_id: Optional[str] = None,
        mark_read: bool = False,
        ack: bool = False,
        force: bool = False,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Read a single message by exact ID or unique prefix."""
        msg, _path = self._resolve_message(msg_id)
        if agent_id and (mark_read or ack):
            self.mark_messages(
                agent_id,
                [msg.id],
                read=True,
                ack=ack,
                force=force,
                reason=reason,
            )

        return self._render_messages([msg], agent_id)[0]

    def read_direct_batch(
        self, msg_ids: Sequence[str], agent_id: str, session: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Return all requested direct messages in order, or fail without changing cursors."""
        from .desktop import SESSION

        agent = self._validate_agent_id(agent_id)
        if not self.mailbox and (not SESSION.fullmatch(agent) or agent.lower() == "all"):
            raise ValidationError("A direct recipient is required")
        if not 1 <= len(msg_ids) <= 15 or not all(
            isinstance(mid, str) and _ULID_RE.fullmatch(mid) for mid in msg_ids
        ):
            raise ValidationError("Expected 1 to 15 full message IDs")
        if len(set(msg_ids)) != len(msg_ids):
            raise ValidationError("Duplicate message ID")

        if self.mailbox:
            from .team_delivery import VerifiedInbox

            if not isinstance(self, VerifiedInbox) or agent not in self.local:
                raise ValidationError("External batch reads require a verified inbox")
            selected = [self._resolve_message(mid) for mid in msg_ids]
            all_messages = None
        else:
            self.require_internal_home()
            requested = set(msg_ids)
            all_messages = []
            by_id = {}
            for msg, path in self._iter_message_files(requested=requested):
                all_messages.append(msg)
                file_id = path.name.split("_", 1)[0].upper()
                if file_id in requested or msg.id in requested:
                    if file_id in by_id or msg.id != file_id:
                        raise AmbiguousIDError("Conflicting message ID: " + file_id)
                    by_id[file_id] = (msg, path)
            if requested != by_id.keys():
                raise NotFoundError("Message not found: " + next(mid for mid in msg_ids if mid not in by_id))
            selected = [by_id[mid] for mid in msg_ids]

        messages = []
        destinations = set()
        for mid, (msg, path) in zip(msg_ids, selected):
            if msg.id != mid or path.is_symlink() or len(msg.to) != 1 or msg.cc:
                raise ValidationError("Expected direct mail in one recipient scope")
            recipient, target = parse_recipient_address(msg.to[0])
            if (recipient != agent or msg.from_agent == agent
                    or msg.to[0] != (agent + "#" + target if target else agent)
                    or (target and msg.target_session and target != msg.target_session)):
                raise ValidationError("Expected direct mail in one recipient scope")
            destination = target or msg.target_session
            if destination and (not SESSION.fullmatch(destination) or session != destination):
                raise ValidationError("Wrong target session")
            destinations.add(destination)
            messages.append(msg)
        if len(destinations) != 1:
            raise ValidationError("Mixed target sessions")
        return self._render_messages(messages, agent, all_messages)

    def _render_messages(
        self, messages: Sequence[Message], agent_id: Optional[str],
        all_messages: Optional[Sequence[Message]] = None,
    ) -> List[Dict[str, Any]]:
        if not agent_id:
            return [msg.to_dict(include_body=True) for msg in messages]
        clean_agent = self._validate_agent_id(agent_id)
        read_ids, acked_ids, archived_ids = self._load_merged_cursor(clean_agent)
        if all_messages is None:
            all_messages = list(self._iter_messages(reverse=False))
        reply_lookup = _build_reply_lookup(all_messages)
        resolved = self._resolved_reviews(clean_agent, messages)
        agent_plans = self._plan_ids_for_agent(clean_agent)
        from .team import is_directory_message
        from .web import _is_addressed_to
        rendered = []
        for msg in messages:
            item = msg.to_dict(include_body=True)
            is_dir = is_directory_message(msg)
            addressed = False if is_dir else _is_addressed_to(msg, clean_agent, agent_plans)
            item["is_read"] = (not addressed) or (msg.id in read_ids) or (
                msg.from_agent == clean_agent and not any(
                    _recipient_matches_agent(r, clean_agent) for r in msg.to
                )
            )
            item["is_acked"] = msg.id in acked_ids
            item["is_archived"] = msg.id in archived_ids
            item["is_replied"] = reply_lookup.is_replied(msg, clean_agent)
            item["needs_reply"] = (
                msg.id not in resolved and message_requires_reply(msg, clean_agent)
                and not item["is_replied"]
            )
            rendered.append(item)
        return rendered

    def get_thread(
        self,
        thread_id: str,
        agent_id: Optional[str] = None,
        mark_read: bool = False,
    ) -> Dict[str, Any]:
        """Return all messages in a thread in chronological order."""
        query = (thread_id or "").strip()
        if not query:
            raise ValidationError("thread_id must be non-empty")

        all_messages = list(self._iter_messages(reverse=False))
        query_upper = query.upper()

        # First check exact match on thread_id or message id
        exact_tids: Set[str] = set()
        for msg in all_messages:
            if msg.thread_id.upper() == query_upper:
                exact_tids.add(msg.thread_id)
            elif msg.id.upper() == query_upper:
                exact_tids.add(msg.thread_id)

        if len(exact_tids) == 1:
            resolved_tid = next(iter(exact_tids))
        elif len(exact_tids) > 1:
            raise AmbiguousIDError(f"Ambiguous thread_id: {query!r}")
        else:
            # Prefix match on thread_id or message id
            prefix_tids: Set[str] = set()
            for msg in all_messages:
                if msg.thread_id.upper().startswith(query_upper) or msg.id.upper().startswith(
                    query_upper
                ):
                    prefix_tids.add(msg.thread_id)
            if not prefix_tids:
                raise NotFoundError(f"Thread not found: {query}")
            if len(prefix_tids) > 1:
                raise AmbiguousIDError(
                    f"Ambiguous thread ID prefix {query!r}; matches: {', '.join(sorted(prefix_tids)[:5])}"
                )
            resolved_tid = next(iter(prefix_tids))

        thread_msgs = [
            m for m in all_messages if m.thread_id == resolved_tid or m.id == resolved_tid
        ]
        thread_msgs.sort(key=lambda m: (m.id, m.created_at))

        if agent_id and mark_read and thread_msgs:
            self.mark_messages(agent_id, [m.id for m in thread_msgs], read=True, ack=False)

        rendered_msgs = self._render_messages(thread_msgs, agent_id, all_messages)
        plan_id = next((msg.plan_id for msg in thread_msgs if msg.plan_id), None)

        return {
            "thread_id": resolved_tid,
            "plan_id": plan_id,
            "count": len(rendered_msgs),
            "messages": rendered_msgs,
        }

    # ------------------------------------------------------------------
    # Advisory claims (file/branch leases)
    # ------------------------------------------------------------------

    def _load_all_claims(self) -> List[Tuple[Claim, Path]]:
        if not self.claims_dir.exists():
            return []
        loaded: List[Tuple[Claim, Path]] = []
        for path in sorted(self.claims_dir.glob("*.json")):
            try:
                claim = Claim.from_dict(self._read_json(path))
            except Exception:
                continue
            loaded.append((claim, path))
        return loaded

    def _resolve_claim(self, claim_id: str) -> Tuple[Claim, Path]:
        query = (claim_id or "").strip()
        if not query:
            raise ValidationError("claim_id must be non-empty")
        query_upper = query.upper()
        matches: List[Tuple[Claim, Path]] = []
        for claim, path in self._load_all_claims():
            if claim.id == query or claim.id.upper() == query_upper:
                return claim, path
            if claim.id.upper().startswith(query_upper):
                matches.append((claim, path))

        if not matches:
            raise NotFoundError(f"Claim not found: {query}")
        if len(matches) > 1:
            ids = [c.id for c, _ in matches[:5]]
            raise AmbiguousIDError(
                f"Ambiguous claim ID prefix {query!r}; matches: {', '.join(ids)}"
            )
        return matches[0]

    def acquire_claim(
        self,
        agent_id: str,
        repo: str,
        paths: Union[str, Sequence[str]],
        branch: str = "",
        plan_id: str = "",
        ttl: Union[str, int, float] = "30m",
        note: str = "",
        force: bool = False,
    ) -> Dict[str, Any]:
        """Acquire an advisory lease on repo paths, checking active peer conflicts."""
        self._ensure_initialized()
        clean_agent = self._validate_agent_id(agent_id)
        clean_repo = _normalize_repo(repo)
        if not clean_repo:
            raise ValidationError("repo must be non-empty")

        raw_paths = _normalize_list_arg(paths, split_commas=True)
        norm_paths = [_normalize_path(p) for p in raw_paths if _normalize_path(p)]
        if not norm_paths:
            raise ValidationError("At least one path is required for a claim")

        try:
            ttl_seconds = parse_duration_seconds(ttl)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        now = utc_now()
        conflicts: List[Dict[str, Any]] = []
        for existing, _path in self._load_all_claims():
            if not existing.is_active(now=now):
                continue
            if existing.agent_id == clean_agent:
                continue
            if not repos_match(existing.repo, clean_repo):
                continue

            overlapping_pairs: List[Tuple[str, str]] = []
            for req_p in norm_paths:
                for ex_p in existing.paths:
                    if paths_overlap(req_p, ex_p):
                        overlapping_pairs.append((req_p, ex_p))
            if overlapping_pairs:
                conflict_info = existing.to_dict(now=now)
                conflict_info["overlapping_paths"] = [
                    {"requested": r, "existing": e} for r, e in overlapping_pairs
                ]
                conflicts.append(conflict_info)

        if conflicts and not force:
            owners = sorted({c["agent_id"] for c in conflicts})
            raise ClaimConflictError(
                f"Claim conflicts with {len(conflicts)} active claim(s) held by {', '.join(owners)}",
                conflicts=conflicts,
            )

        claim_id = generate_id()
        created_iso = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        expires_dt = now + timedelta(seconds=ttl_seconds)
        expires_iso = (
            expires_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{expires_dt.microsecond // 1000:03d}Z"
        )

        claim = Claim(
            id=claim_id,
            agent_id=clean_agent,
            node=self.node,
            repo=clean_repo,
            branch=(branch or "").strip(),
            paths=norm_paths,
            plan_id=(plan_id or "").strip(),
            note=(note or "").strip(),
            created_at=created_iso,
            expires_at=expires_iso,
            status="active",
        )
        safe_agent = sanitize_token(clean_agent)
        target = self.claims_dir / f"{claim.id}__{safe_agent}.json"
        self._atomic_write_json(target, claim.to_dict(now=now))

        result = claim.to_dict(now=now)
        if conflicts:
            result["conflicts"] = conflicts
        return result

    def list_claims(
        self,
        repo: Optional[str] = None,
        plan_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        include_inactive: bool = False,
    ) -> List[Dict[str, Any]]:
        """List active (or all) claims filtered by repo, plan_id, or agent_id."""
        now = utc_now()
        norm_repo = _normalize_repo(repo) if repo else None
        results: List[Dict[str, Any]] = []
        for claim, _path in self._load_all_claims():
            if not include_inactive and not claim.is_active(now=now):
                continue
            if norm_repo and not repos_match(claim.repo, norm_repo):
                continue
            if plan_id and claim.plan_id != plan_id:
                continue
            if agent_id and claim.agent_id != agent_id:
                continue
            results.append(claim.to_dict(now=now))

        results.sort(key=lambda c: c.get("created_at", ""), reverse=True)
        return results

    def detect_claim_conflicts(self, repo: Optional[str] = None) -> List[Dict[str, Any]]:
        """Detect overlapping active claims held by distinct agents in the same repo."""
        now = utc_now()
        filter_repo = _normalize_repo(repo) if repo else None

        by_repo_name: Dict[str, List[Claim]] = {}
        for claim, _path in self._load_all_claims():
            if not claim.is_active(now=now):
                continue
            ident = parse_repo_identity(claim.repo)
            if not ident.name:
                continue
            if filter_repo and not repos_match(claim.repo, filter_repo):
                continue
            by_repo_name.setdefault(ident.name, []).append(claim)

        conflicts: List[Dict[str, Any]] = []
        for repo_name in sorted(by_repo_name.keys()):
            group = sorted(by_repo_name[repo_name], key=lambda c: (c.created_at, c.id))
            for idx, claim_a in enumerate(group):
                for claim_b in group[idx + 1 :]:
                    if claim_a.agent_id == claim_b.agent_id:
                        continue
                    if not repos_match(claim_a.repo, claim_b.repo):
                        continue
                    overlapping_pairs: List[Tuple[str, str]] = []
                    seen_pairs: Set[Tuple[str, str]] = set()
                    for path_a in claim_a.paths:
                        for path_b in claim_b.paths:
                            if paths_overlap(path_a, path_b) and (path_a, path_b) not in seen_pairs:
                                seen_pairs.add((path_a, path_b))
                                overlapping_pairs.append((path_a, path_b))
                    if overlapping_pairs:
                        conflicts.append(
                            {
                                "repo": _preferred_conflict_repo(claim_a.repo, claim_b.repo),
                                "agents": [claim_a.agent_id, claim_b.agent_id],
                                "claim_ids": [claim_a.id, claim_b.id],
                                "overlapping_paths": [
                                    {"path_a": pa, "path_b": pb}
                                    for pa, pb in overlapping_pairs
                                ],
                                "claims": [
                                    claim_a.to_dict(now=now),
                                    claim_b.to_dict(now=now),
                                ],
                            }
                        )
        return conflicts

    def release_claim(
        self,
        agent_id: str,
        claim_id: str,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Release an existing claim (verifying ownership unless force=True)."""
        clean_agent = self._validate_agent_id(agent_id)
        claim, path = self._resolve_claim(claim_id)
        if claim.agent_id != clean_agent and not force:
            raise ValidationError(
                f"Claim {claim.id} is owned by {claim.agent_id!r}, not {clean_agent!r} (pass force=True to override)"
            )

        claim.status = "released"
        claim.released_at = utc_now_iso()
        claim.released_by = clean_agent
        self._atomic_write_json(path, claim.to_dict())
        return claim.to_dict()


class ExternalStore(MailStore):
    """Only created after registry resolution by the mailbox entry points."""

    def send_message(self, *args, before_publish=None, **kwargs):
        from .sync import _sync_lock
        from .publish import finish
        with _sync_lock(self.home):
            if before_publish is None:
                result = self._enqueue_locked(*args, **kwargs)
            else:
                result = self._send_locked(*args, **kwargs)
        return finish(self, result, before_publish=before_publish)

    def _write_message(self, target: Path, content: str) -> None:
        from .exchange import digest

        # Record the exact signed bytes before exposing the file. Only the writer
        # holding sync.lock can replace this single outstanding intent.
        self._atomic_write_json(self.tmp_dir / "send-intent.json", {
            "store_id": self.mailbox["store_id"],
            "name": target.name,
            "digest": digest(content.encode()),
        })
        super()._write_message(target, content)

    def _send_locked(self, *args, **kwargs):
        """Stage a team send for finish(). No recoverable writes before approval."""
        from . import mailboxes as mb
        mb.require(mb.team(self.mailbox), "Publish checks require a team mailbox")
        return super().send_message(*args, _defer=True, **kwargs)

    def _enqueue_locked(self, *args, **kwargs):
        """Already authorized. Preserve durable outbox recovery across restarts."""
        from .mailboxes import recover_intent
        recover_intent(self)
        return self._deliver_saved(super().send_message(*args, **kwargs))

    def _deliver_saved(self, msg, *, ready=False):
        from .mailboxes import deliver
        # CLI only. Bind before publication, including a later retry of this ID.
        if getattr(self, "on_saved", None):
            self.on_saved(self.mailbox, msg)
        return deliver(self, msg, ready=ready)
