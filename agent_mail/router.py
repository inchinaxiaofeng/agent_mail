from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import json
import os
from pathlib import Path, PurePosixPath
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

from .ids import generate_id, sanitize_token
from .models import parse_iso, parse_recipient_address, utc_now, utc_now_iso
from .monitor import owned_threads as monitor_owned_threads
from .store import (
    AgentMailError,
    AmbiguousIDError,
    MailStore,
    NotFoundError,
    ValidationError,
    _normalize_list_arg,
)
from .sync import SyncError, sync_store

SESSION_ROLES: Tuple[str, ...] = ("worker", "router")
WAKE_MODES: Tuple[str, ...] = ("wait", "resume")
SESSION_STATES: Tuple[str, ...] = ("idle", "busy")
OFFER_STATUSES: Tuple[str, ...] = ("pending", "accepted", "declined", "transferred", "expired")
UNMATCHED_POLICIES: Tuple[str, ...] = ("spawn", "wait")
MAX_SUMMARY_CHARS = 600
MAX_RECENT_FILES = 20


def _clean_summary(raw: Optional[str]) -> str:
    collapsed = " ".join(str(raw or "").split())
    if len(collapsed) > MAX_SUMMARY_CHARS:
        return collapsed[: MAX_SUMMARY_CHARS - 1].rstrip() + "…"
    return collapsed


def _format_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def _coerce_now(now: Optional[Union[datetime, float, int]] = None) -> datetime:
    if now is None:
        return utc_now()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    raise ValidationError(f"Invalid timestamp value: {now!r}")


def _validate_session_id(session_id: str) -> str:
    cleaned = (session_id or "").strip()
    if not cleaned:
        raise ValidationError("session_id must be non-empty")
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or "#" in cleaned
        or "\x00" in cleaned
        or any(ch.isspace() for ch in cleaned)
    ):
        raise ValidationError(
            f"Invalid session_id {session_id!r}: cannot contain slashes, '..', '#', or whitespace"
        )
    return cleaned


def _union_lists(existing: Sequence[str], additions: Sequence[str]) -> List[str]:
    result: List[str] = []
    seen: Set[str] = set()
    for item in list(existing) + list(additions):
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _normalize_path_for_compare(raw: str) -> Tuple[str, ...]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ()
    expanded = os.path.expanduser(cleaned).replace("\\", "/")
    norm = os.path.normpath(expanded).replace("\\", "/")
    parts = PurePosixPath(norm.lower()).parts
    return tuple(p for p in parts if p not in ("", "."))


def _workspace_matches(msg_repo: str, session_workspace: str) -> bool:
    repo_raw = (msg_repo or "").strip()
    ws_raw = (session_workspace or "").strip()
    if not repo_raw or not ws_raw:
        return False

    repo_has_sep = "/" in repo_raw or "\\" in repo_raw
    ws_has_sep = "/" in ws_raw or "\\" in ws_raw

    if not repo_has_sep and ws_has_sep:
        ws_parts = _normalize_path_for_compare(ws_raw)
        if ws_parts and ws_parts[-1] == repo_raw.lower():
            return True
    if repo_has_sep and not ws_has_sep:
        repo_parts = _normalize_path_for_compare(repo_raw)
        if repo_parts and repo_parts[-1] == ws_raw.lower():
            return True

    repo_parts = _normalize_path_for_compare(repo_raw)
    ws_parts = _normalize_path_for_compare(ws_raw)
    if not repo_parts or not ws_parts:
        return False

    if repo_parts == ws_parts:
        return True
    if len(repo_parts) >= len(ws_parts) and repo_parts[: len(ws_parts)] == ws_parts:
        return True
    if len(ws_parts) >= len(repo_parts) and ws_parts[: len(repo_parts)] == repo_parts:
        return True
    return False


def _owns_thread(owned_threads: Sequence[str], thread_id: str) -> bool:
    if not thread_id:
        return False
    tid_upper = thread_id.upper()
    for entry in owned_threads:
        cleaned = (entry or "").strip()
        if not cleaned:
            continue
        c_upper = cleaned.upper()
        if tid_upper == c_upper:
            return True
        if len(c_upper) >= 8 and tid_upper.startswith(c_upper):
            return True
    return False


def _build_msg_summary(msg: Dict[str, Any]) -> Dict[str, Any]:
    body = str(msg.get("body") or "")
    collapsed = " ".join(body.split())
    if len(collapsed) > 160:
        preview = collapsed[:159].rstrip() + "…"
    else:
        preview = collapsed
    msg_id = str(msg.get("id") or "")
    summary: Dict[str, Any] = {
        "id": msg_id,
        "type": str(msg.get("type") or "note"),
        "from": str(msg.get("from", msg.get("from_agent", ""))),
        "to": list(msg.get("to") or []),
        "cc": list(msg.get("cc") or []),
        "subject": str(msg.get("subject") or ""),
        "thread_id": str(msg.get("thread_id") or msg_id),
        "plan_id": msg.get("plan_id") or None,
        "priority": str(msg.get("priority") or "normal"),
        "expects_reply": bool(msg.get("expects_reply", False)),
        "created_at": str(msg.get("created_at") or ""),
        "body_preview": str(msg.get("body_preview") or preview),
    }
    if msg.get("repo"):
        summary["repo"] = str(msg["repo"])
    if msg.get("branch"):
        summary["branch"] = str(msg["branch"])
    if msg.get("target_session"):
        summary["target_session"] = str(msg["target_session"])
    return summary


@dataclass
class SessionRecord:
    session_id: str
    agent: str
    label: str = ""
    role: str = "worker"
    workspace: str = ""
    summary: str = ""
    recent_files: List[str] = field(default_factory=list)
    owned_threads: List[str] = field(default_factory=list)
    owned_plans: List[str] = field(default_factory=list)
    keywords: List[str] = field(default_factory=list)
    wake_mode: str = "wait"
    resume_id: str = ""
    state: str = "idle"
    pid: Optional[int] = None
    created_at: str = ""
    last_heartbeat: str = ""
    ttl_seconds: float = 120.0

    def age_seconds(self, now: Optional[Union[datetime, float, int]] = None) -> float:
        current = _coerce_now(now)
        if not self.last_heartbeat:
            return float("inf")
        try:
            hb_dt = parse_iso(self.last_heartbeat)
        except ValueError:
            return float("inf")
        return max(0.0, (current - hb_dt).total_seconds())

    def is_live(self, now: Optional[Union[datetime, float, int]] = None) -> bool:
        return self.age_seconds(now=now) <= float(self.ttl_seconds)

    def to_dict(
        self,
        now: Optional[Union[datetime, float, int]] = None,
        include_liveness: bool = False,
    ) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "session_id": self.session_id,
            "agent": self.agent,
            "label": self.label,
            "role": self.role,
            "workspace": self.workspace,
            "summary": self.summary,
            "recent_files": list(self.recent_files),
            "owned_threads": list(self.owned_threads),
            "owned_plans": list(self.owned_plans),
            "keywords": list(self.keywords),
            "wake_mode": self.wake_mode,
            "resume_id": self.resume_id,
            "state": self.state,
            "pid": self.pid,
            "created_at": self.created_at,
            "last_heartbeat": self.last_heartbeat,
            "ttl_seconds": float(self.ttl_seconds),
        }
        if include_liveness:
            age = self.age_seconds(now=now)
            data["is_live"] = age <= float(self.ttl_seconds)
            data["age_seconds"] = round(age, 3) if age != float("inf") else None
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SessionRecord":
        raw_pid = data.get("pid")
        pid = int(raw_pid) if raw_pid is not None and not isinstance(raw_pid, bool) else None
        return cls(
            session_id=str(data.get("session_id") or ""),
            agent=str(data.get("agent") or ""),
            label=str(data.get("label") or ""),
            role=str(data.get("role") or "worker"),
            workspace=str(data.get("workspace") or ""),
            summary=_clean_summary(data.get("summary")),
            recent_files=_normalize_list_arg(data.get("recent_files"), split_commas=False)[-MAX_RECENT_FILES:],
            owned_threads=_normalize_list_arg(data.get("owned_threads"), split_commas=False),
            owned_plans=_normalize_list_arg(data.get("owned_plans"), split_commas=False),
            keywords=_normalize_list_arg(data.get("keywords"), split_commas=False),
            wake_mode=str(data.get("wake_mode") or "wait"),
            resume_id=str(data.get("resume_id") or ""),
            state=str(data.get("state") or "idle"),
            pid=pid,
            created_at=str(data.get("created_at") or ""),
            last_heartbeat=str(data.get("last_heartbeat") or ""),
            ttl_seconds=float(data.get("ttl_seconds", 120.0)),
        )


@dataclass
class MailOffer:
    offer_id: str
    msg_id: str
    thread_id: str
    plan_id: Optional[str]
    agent: str
    target_session: str
    route_level: str
    route_reason: str
    status: str = "pending"
    created_at: str = ""
    expires_at: str = ""
    decided_at: Optional[str] = None
    decision_reason: str = ""
    transferred_to: Optional[str] = None
    msg_summary: Dict[str, Any] = field(default_factory=dict)

    def is_expired(self, now: Optional[Union[datetime, float, int]] = None) -> bool:
        if not self.expires_at:
            return False
        current = _coerce_now(now)
        try:
            return parse_iso(self.expires_at) <= current
        except ValueError:
            return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "offer_id": self.offer_id,
            "msg_id": self.msg_id,
            "thread_id": self.thread_id,
            "plan_id": self.plan_id,
            "agent": self.agent,
            "target_session": self.target_session,
            "route_level": self.route_level,
            "route_reason": self.route_reason,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "decided_at": self.decided_at,
            "decision_reason": self.decision_reason,
            "transferred_to": self.transferred_to,
            "msg_summary": dict(self.msg_summary),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MailOffer":
        plan_id = data.get("plan_id")
        decided_at = data.get("decided_at")
        transferred_to = data.get("transferred_to")
        raw_summary = data.get("msg_summary")
        return cls(
            offer_id=str(data.get("offer_id") or ""),
            msg_id=str(data.get("msg_id") or ""),
            thread_id=str(data.get("thread_id") or ""),
            plan_id=str(plan_id) if plan_id else None,
            agent=str(data.get("agent") or ""),
            target_session=str(data.get("target_session") or ""),
            route_level=str(data.get("route_level") or ""),
            route_reason=str(data.get("route_reason") or ""),
            status=str(data.get("status") or "pending"),
            created_at=str(data.get("created_at") or ""),
            expires_at=str(data.get("expires_at") or ""),
            decided_at=str(decided_at) if decided_at else None,
            decision_reason=str(data.get("decision_reason") or ""),
            transferred_to=str(transferred_to) if transferred_to else None,
            msg_summary=dict(raw_summary) if isinstance(raw_summary, dict) else {},
        )


@dataclass
class RouteRecord:
    msg_id: str
    agent: str
    thread_id: str
    plan_id: Optional[str] = None
    attempted_sessions: List[str] = field(default_factory=list)
    active_offer_id: Optional[str] = None
    accepted_by: Optional[str] = None
    spawned_fallback: bool = False
    spawned_session_id: Optional[str] = None
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "msg_id": self.msg_id,
            "agent": self.agent,
            "thread_id": self.thread_id,
            "plan_id": self.plan_id,
            "attempted_sessions": list(self.attempted_sessions),
            "active_offer_id": self.active_offer_id,
            "accepted_by": self.accepted_by,
            "spawned_fallback": bool(self.spawned_fallback),
            "updated_at": self.updated_at,
        }
        if self.spawned_session_id:
            data["spawned_session_id"] = self.spawned_session_id
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RouteRecord":
        plan_id = data.get("plan_id")
        active_offer_id = data.get("active_offer_id")
        accepted_by = data.get("accepted_by")
        spawned_session_id = data.get("spawned_session_id")
        return cls(
            msg_id=str(data.get("msg_id") or ""),
            agent=str(data.get("agent") or ""),
            thread_id=str(data.get("thread_id") or ""),
            plan_id=str(plan_id) if plan_id else None,
            attempted_sessions=_normalize_list_arg(
                data.get("attempted_sessions"), split_commas=False
            ),
            active_offer_id=str(active_offer_id) if active_offer_id else None,
            accepted_by=str(accepted_by) if accepted_by else None,
            spawned_fallback=bool(data.get("spawned_fallback", False)),
            spawned_session_id=str(spawned_session_id) if spawned_session_id else None,
            updated_at=str(data.get("updated_at") or ""),
        )


def format_offer_event(offer: Dict[str, Any]) -> str:
    summary = offer.get("msg_summary") or {}
    msg_id = str(offer.get("msg_id") or summary.get("id") or "")
    msg_type = str(summary.get("type") or "note")
    from_agent = str(summary.get("from") or "?")
    subject = str(summary.get("subject") or "")
    return (
        f"[amail-offer] offer={str(offer.get('offer_id') or '')[:12]} "
        f"session={offer.get('target_session') or '-'} "
        f"level={offer.get('route_level') or '-'} "
        f"msg={msg_id[:12]} [{msg_type}] from={from_agent} | {subject}"
    )


class MailRouter:
    """Machine-local Session Router with Offer/Accept/Decline/Transfer negotiation."""

    def __init__(self, store: MailStore) -> None:
        self.store = store
        self.router_dir: Path = self.store.tmp_dir / "router"
        self.sessions_dir: Path = self.router_dir / "sessions"
        self.offers_dir: Path = self.router_dir / "offers"
        self.routes_dir: Path = self.router_dir / "routes"
        self.lock_path: Path = self.router_dir / "router.lock"
        self._thread_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Concurrency & file helpers
    # ------------------------------------------------------------------

    @contextmanager
    def _guard(self, create_lock: bool = True) -> Iterator[None]:
        with self._thread_lock:
            if fcntl is None or (not create_lock and not self.lock_path.exists()):
                yield
                return
            self.router_dir.mkdir(parents=True, exist_ok=True)
            lock_fh = open(self.lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()

    def _session_path(self, session_id: str) -> Path:
        return self.sessions_dir / f"{session_id}.json"

    def _offer_path(self, offer_id: str) -> Path:
        return self.offers_dir / f"{offer_id}.json"

    def _route_path(self, msg_id: str, agent: str) -> Path:
        safe_msg = sanitize_token(msg_id, fallback="msg", max_len=80, allow_dots=False)
        safe_agent = sanitize_token(agent, fallback="agent", max_len=64, allow_dots=False)
        # Preserve original ULID casing when msg_id is alphanumeric
        if msg_id and all(ch.isalnum() or ch in ("-", "_") for ch in msg_id) and "__" not in msg_id:
            safe_msg = msg_id
        return self.routes_dir / f"{safe_msg}__{safe_agent}.json"

    def _read_json_safe(self, path: Path) -> Optional[Dict[str, Any]]:
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None

    def _save_session_unlocked(self, rec: SessionRecord) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.store._atomic_write_json(self._session_path(rec.session_id), rec.to_dict())

    def _load_session_unlocked(self, session_id: str) -> Optional[SessionRecord]:
        clean_sid = _validate_session_id(session_id)
        raw = self._read_json_safe(self._session_path(clean_sid))
        if raw is None:
            return None
        return SessionRecord.from_dict(raw)

    def _iter_sessions_unlocked(self) -> List[SessionRecord]:
        if not self.sessions_dir.exists():
            return []
        records: List[SessionRecord] = []
        for path in sorted(self.sessions_dir.glob("*.json")):
            raw = self._read_json_safe(path)
            if raw is None:
                continue
            try:
                rec = SessionRecord.from_dict(raw)
            except Exception:
                continue
            if rec.session_id:
                records.append(rec)
        return records

    def _save_offer_unlocked(self, offer: MailOffer) -> None:
        self.offers_dir.mkdir(parents=True, exist_ok=True)
        self.store._atomic_write_json(self._offer_path(offer.offer_id), offer.to_dict())

    def _load_offer_unlocked(self, offer_id: str) -> Optional[MailOffer]:
        raw = self._read_json_safe(self._offer_path(offer_id))
        if raw is None:
            return None
        return MailOffer.from_dict(raw)

    def _iter_offers_unlocked(self) -> List[MailOffer]:
        if not self.offers_dir.exists():
            return []
        offers: List[MailOffer] = []
        for path in sorted(self.offers_dir.glob("*.json")):
            raw = self._read_json_safe(path)
            if raw is None:
                continue
            try:
                offer = MailOffer.from_dict(raw)
            except Exception:
                continue
            if offer.offer_id:
                offers.append(offer)
        return offers

    def _resolve_offer_unlocked(self, offer_id: str) -> Tuple[MailOffer, Path]:
        query = (offer_id or "").strip()
        if not query:
            raise ValidationError("offer_id must be non-empty")
        if not self.offers_dir.exists():
            raise NotFoundError(f"Offer not found: {query}")

        query_upper = query.upper()
        matches: List[Tuple[MailOffer, Path]] = []
        for path in sorted(self.offers_dir.glob("*.json")):
            stem = path.stem
            if stem == query or stem.upper() == query_upper:
                raw = self._read_json_safe(path)
                if raw is not None:
                    return MailOffer.from_dict(raw), path
            if stem.upper().startswith(query_upper):
                raw = self._read_json_safe(path)
                if raw is not None:
                    matches.append((MailOffer.from_dict(raw), path))

        if not matches:
            raise NotFoundError(f"Offer not found: {query}")
        if len(matches) > 1:
            ids = [o.offer_id for o, _ in matches[:5]]
            raise AmbiguousIDError(
                f"Ambiguous offer ID prefix {query!r}; matches: {', '.join(ids)}"
            )
        return matches[0]

    def _save_route_unlocked(self, route: RouteRecord) -> None:
        self.routes_dir.mkdir(parents=True, exist_ok=True)
        self.store._atomic_write_json(self._route_path(route.msg_id, route.agent), route.to_dict())

    def _load_route_unlocked(self, msg_id: str, agent: str) -> Optional[RouteRecord]:
        raw = self._read_json_safe(self._route_path(msg_id, agent))
        if raw is None:
            return None
        return RouteRecord.from_dict(raw)

    def _iter_routes_unlocked(self) -> List[RouteRecord]:
        if not self.routes_dir.exists():
            return []
        routes: List[RouteRecord] = []
        for path in sorted(self.routes_dir.glob("*.json")):
            raw = self._read_json_safe(path)
            if raw is None:
                continue
            try:
                rec = RouteRecord.from_dict(raw)
            except Exception:
                continue
            if rec.msg_id and rec.agent:
                routes.append(rec)
        return routes

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def register_session(
        self,
        agent: str,
        session_id: Optional[str] = None,
        label: str = "",
        role: str = "worker",
        workspace: str = "",
        summary: Optional[str] = None,
        recent_files: Optional[Union[str, Sequence[str]]] = None,
        owned_threads: Optional[Union[str, Sequence[str]]] = None,
        owned_plans: Optional[Union[str, Sequence[str]]] = None,
        keywords: Optional[Union[str, Sequence[str]]] = None,
        wake_mode: str = "wait",
        resume_id: str = "",
        state: str = "idle",
        ttl_seconds: float = 120.0,
        pid: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Register or update a live session record for routing."""
        clean_agent = self.store._validate_agent_id(agent, field_name="agent")
        if role not in SESSION_ROLES:
            raise ValidationError(f"Invalid role {role!r}; expected one of {SESSION_ROLES}")
        if wake_mode not in WAKE_MODES:
            raise ValidationError(
                f"Invalid wake_mode {wake_mode!r}; expected one of {WAKE_MODES}"
            )
        if state not in SESSION_STATES:
            raise ValidationError(f"Invalid state {state!r}; expected one of {SESSION_STATES}")
        if isinstance(ttl_seconds, bool) or float(ttl_seconds) <= 0:
            raise ValidationError(f"ttl_seconds must be positive: {ttl_seconds!r}")
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
            raise ValidationError(f"pid must be an integer: {pid!r}")

        if session_id is not None and str(session_id).strip():
            clean_sid = _validate_session_id(str(session_id))
        else:
            clean_sid = f"{sanitize_token(clean_agent)}-{generate_id().lower()[:10]}"

        new_threads = _normalize_list_arg(owned_threads, split_commas=True)
        new_plans = _normalize_list_arg(owned_plans, split_commas=True)
        new_keywords = _normalize_list_arg(keywords, split_commas=True)
        new_recent_files = _normalize_list_arg(recent_files, split_commas=True)
        cleaned_summary = _clean_summary(summary) if summary is not None else ""

        now_dt = utc_now()
        now_iso = _format_iso(now_dt)

        with self._guard(create_lock=True):
            existing = self._load_session_unlocked(clean_sid)
            if existing is not None:
                merged_threads = _union_lists(existing.owned_threads, new_threads)
                merged_plans = _union_lists(existing.owned_plans, new_plans)
                merged_keywords = (
                    _union_lists(existing.keywords, new_keywords)
                    if keywords is not None
                    else list(existing.keywords)
                )
                merged_recent_files = (
                    _union_lists(existing.recent_files, new_recent_files)[-MAX_RECENT_FILES:]
                    if recent_files is not None
                    else list(existing.recent_files)
                )
                created_at = existing.created_at or now_iso
                resolved_label = (label or "").strip() or existing.label
                resolved_workspace = (workspace or "").strip() or existing.workspace
                resolved_summary = cleaned_summary or existing.summary
                resolved_resume_id = (resume_id or "").strip() or existing.resume_id
                resolved_pid = pid if pid is not None else existing.pid
            else:
                merged_threads = new_threads
                merged_plans = new_plans
                merged_keywords = new_keywords
                merged_recent_files = new_recent_files[-MAX_RECENT_FILES:]
                created_at = now_iso
                resolved_label = (label or "").strip()
                resolved_workspace = (workspace or "").strip()
                resolved_summary = cleaned_summary
                resolved_resume_id = (resume_id or "").strip()
                resolved_pid = pid

            record = SessionRecord(
                session_id=clean_sid,
                agent=clean_agent,
                label=resolved_label,
                role=role,
                workspace=resolved_workspace,
                summary=resolved_summary,
                recent_files=merged_recent_files,
                owned_threads=merged_threads,
                owned_plans=merged_plans,
                keywords=merged_keywords,
                wake_mode=wake_mode,
                resume_id=resolved_resume_id,
                state=state,
                pid=resolved_pid,
                created_at=created_at,
                last_heartbeat=now_iso,
                ttl_seconds=float(ttl_seconds),
            )
            self._save_session_unlocked(record)
            return record.to_dict(now=now_dt, include_liveness=True)

    def heartbeat_session(
        self,
        session_id: str,
        state: Optional[str] = None,
        ttl_seconds: Optional[float] = None,
        summary: Optional[str] = None,
        recent_files: Optional[Union[str, Sequence[str]]] = None,
    ) -> Dict[str, Any]:
        """Refresh a session's heartbeat timestamp (and optional state/ttl/summary/recent_files)."""
        clean_sid = _validate_session_id(session_id)
        if state is not None and state not in SESSION_STATES:
            raise ValidationError(f"Invalid state {state!r}; expected one of {SESSION_STATES}")
        if ttl_seconds is not None and (isinstance(ttl_seconds, bool) or float(ttl_seconds) <= 0):
            raise ValidationError(f"ttl_seconds must be positive: {ttl_seconds!r}")

        now_dt = utc_now()
        now_iso = _format_iso(now_dt)

        with self._guard(create_lock=True):
            record = self._load_session_unlocked(clean_sid)
            if record is None:
                raise NotFoundError(f"Session not found: {clean_sid}")
            record.last_heartbeat = now_iso
            if state is not None:
                record.state = state
            if ttl_seconds is not None:
                record.ttl_seconds = float(ttl_seconds)
            if summary is not None:
                record.summary = _clean_summary(summary)
            if recent_files is not None:
                new_files = _normalize_list_arg(recent_files, split_commas=True)
                record.recent_files = _union_lists(record.recent_files, new_files)[-MAX_RECENT_FILES:]
            self._save_session_unlocked(record)
            return record.to_dict(now=now_dt, include_liveness=True)

    def unregister_session(self, session_id: str) -> Dict[str, Any]:
        """Remove a session record and expire any pending offers targeting it."""
        clean_sid = _validate_session_id(session_id)
        now_iso = utc_now_iso()
        expired_offer_ids: List[str] = []

        with self._guard(create_lock=True):
            record = self._load_session_unlocked(clean_sid)
            if record is None:
                raise NotFoundError(f"Session not found: {clean_sid}")
            path = self._session_path(clean_sid)
            try:
                path.unlink()
            except FileNotFoundError:
                pass

            for offer in self._iter_offers_unlocked():
                if offer.status == "pending" and offer.target_session == clean_sid:
                    offer.status = "expired"
                    offer.decided_at = now_iso
                    offer.decision_reason = "session_unregistered"
                    self._save_offer_unlocked(offer)
                    expired_offer_ids.append(offer.offer_id)

                    route = self._load_route_unlocked(offer.msg_id, offer.agent)
                    if route is not None:
                        if clean_sid not in route.attempted_sessions:
                            route.attempted_sessions.append(clean_sid)
                        if route.active_offer_id == offer.offer_id:
                            route.active_offer_id = None
                        route.updated_at = now_iso
                        self._save_route_unlocked(route)

            return {
                "session_id": clean_sid,
                "agent": record.agent,
                "unregistered": True,
                "expired_offers": expired_offer_ids,
            }

    def list_sessions(
        self,
        agent: Optional[str] = None,
        include_stale: bool = False,
        now: Optional[Union[datetime, float, int]] = None,
    ) -> List[Dict[str, Any]]:
        """List registered sessions enriched with is_live and age_seconds."""
        filter_agent = agent.strip() if agent and agent.strip() else None
        now_dt = _coerce_now(now)

        with self._guard(create_lock=False):
            sessions = self._iter_sessions_unlocked()

        results: List[Dict[str, Any]] = []
        for rec in sessions:
            if filter_agent and rec.agent != filter_agent:
                continue
            item = rec.to_dict(now=now_dt, include_liveness=True)
            if not include_stale and not item["is_live"]:
                continue
            results.append(item)

        results.sort(
            key=lambda s: (
                not bool(s.get("is_live", False)),
                str(s.get("agent") or ""),
                str(s.get("session_id") or ""),
            )
        )
        return results

    # ------------------------------------------------------------------
    # Offer expiration & listing
    # ------------------------------------------------------------------

    def _expire_stale_offers_unlocked(
        self, now: Optional[Union[datetime, float, int]] = None
    ) -> List[Dict[str, Any]]:
        now_dt = _coerce_now(now)
        now_iso = _format_iso(now_dt)
        expired: List[Dict[str, Any]] = []

        for offer in self._iter_offers_unlocked():
            if offer.status != "pending":
                continue
            if not offer.is_expired(now=now_dt):
                continue

            offer.status = "expired"
            offer.decided_at = now_iso
            offer.decision_reason = "offer_expired"
            self._save_offer_unlocked(offer)

            route = self._load_route_unlocked(offer.msg_id, offer.agent)
            if route is not None:
                if offer.target_session and offer.target_session not in route.attempted_sessions:
                    route.attempted_sessions.append(offer.target_session)
                if route.active_offer_id == offer.offer_id:
                    route.active_offer_id = None
                route.updated_at = now_iso
                self._save_route_unlocked(route)

            expired.append(offer.to_dict())

        return expired

    def expire_stale_offers(
        self, now: Optional[Union[datetime, float, int]] = None
    ) -> List[Dict[str, Any]]:
        """Expire all pending offers whose expires_at <= now and clear route active pointers."""
        with self._guard(create_lock=True):
            return self._expire_stale_offers_unlocked(now=now)

    def list_offers(
        self,
        session_id: Optional[str] = None,
        agent: Optional[str] = None,
        status: Optional[str] = "pending",
        include_expired: bool = False,
    ) -> List[Dict[str, Any]]:
        """Expire stale offers first, then list matching offers (oldest first)."""
        filter_sid = session_id.strip() if session_id and session_id.strip() else None
        filter_agent = agent.strip() if agent and agent.strip() else None
        filter_status = status.strip() if status and status.strip() else None
        if filter_status is not None and filter_status not in (*OFFER_STATUSES, "all"):
            raise ValidationError(
                f"Invalid offer status {filter_status!r}; expected one of {(*OFFER_STATUSES, 'all')}"
            )

        with self._guard(create_lock=True):
            self._expire_stale_offers_unlocked()
            all_offers = self._iter_offers_unlocked()

        results: List[Dict[str, Any]] = []
        for offer in all_offers:
            if filter_sid and offer.target_session != filter_sid:
                continue
            if filter_agent and offer.agent != filter_agent:
                continue
            if filter_status is None or filter_status == "all":
                if not include_expired and offer.status == "expired":
                    continue
            elif filter_status == "expired":
                if offer.status != "expired":
                    continue
            else:
                if offer.status != filter_status and not (
                    include_expired and offer.status == "expired"
                ):
                    continue
            results.append(offer.to_dict())

        results.sort(key=lambda o: str(o.get("offer_id") or ""))
        return results

    # ------------------------------------------------------------------
    # Routing engine (L1 -> L2 -> L3 -> L4 -> L5)
    # ------------------------------------------------------------------

    def _create_offer_unlocked(
        self,
        session: SessionRecord,
        route: RouteRecord,
        msg: Dict[str, Any],
        route_level: str,
        route_reason: str,
        offer_ttl_seconds: float,
        now_dt: datetime,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        now_iso = _format_iso(now_dt)
        expires_iso = _format_iso(now_dt + timedelta(seconds=float(offer_ttl_seconds)))
        offer_id = generate_id()
        offer = MailOffer(
            offer_id=offer_id,
            msg_id=route.msg_id,
            thread_id=route.thread_id,
            plan_id=route.plan_id,
            agent=route.agent,
            target_session=session.session_id,
            route_level=route_level,
            route_reason=route_reason,
            status="pending",
            created_at=now_iso,
            expires_at=expires_iso,
            msg_summary=_build_msg_summary(msg),
        )
        if not dry_run:
            self._save_offer_unlocked(offer)
            if session.session_id not in route.attempted_sessions:
                route.attempted_sessions.append(session.session_id)
            route.active_offer_id = offer.offer_id
            route.updated_at = now_iso
            self._save_route_unlocked(route)

        return {
            "action": "offered",
            "route_level": route_level,
            "route_reason": route_reason,
            "wake_mode": session.wake_mode,
            "session": session.to_dict(now=now_dt, include_liveness=True),
            "offer": offer.to_dict(),
        }

    def _route_message_unlocked(
        self,
        msg: Dict[str, Any],
        agent: str,
        offer_ttl_seconds: float = 60.0,
        unmatched_policy: str = "wait",
        now: Optional[Union[datetime, float, int]] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        clean_agent = self.store._validate_agent_id(agent, field_name="agent")
        if unmatched_policy not in UNMATCHED_POLICIES:
            raise ValidationError(
                f"Invalid unmatched_policy {unmatched_policy!r}; expected one of {UNMATCHED_POLICIES}"
            )
        if isinstance(offer_ttl_seconds, bool) or float(offer_ttl_seconds) <= 0:
            raise ValidationError(f"offer_ttl_seconds must be positive: {offer_ttl_seconds!r}")

        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            raise ValidationError("Message must contain a non-empty 'id'")
        thread_id = str(msg.get("thread_id") or msg_id).strip()
        raw_plan = msg.get("plan_id")
        plan_id = str(raw_plan).strip() if raw_plan and str(raw_plan).strip() else None

        now_dt = _coerce_now(now)
        if not dry_run:
            self._expire_stale_offers_unlocked(now=now_dt)

        route = self._load_route_unlocked(msg_id, clean_agent)
        if route is None:
            route = RouteRecord(
                msg_id=msg_id,
                agent=clean_agent,
                thread_id=thread_id,
                plan_id=plan_id,
                updated_at=_format_iso(now_dt),
            )

        # Check existing route disposition
        if route.accepted_by:
            return {
                "action": "already_accepted",
                "session_id": route.accepted_by,
                "msg_id": msg_id,
                "agent": clean_agent,
                "route": route.to_dict(),
            }
        if route.spawned_fallback:
            return {
                "action": "already_spawned",
                "msg_id": msg_id,
                "agent": clean_agent,
                "route": route.to_dict(),
            }
        if route.active_offer_id:
            active_offer = self._load_offer_unlocked(route.active_offer_id)
            if (
                active_offer is not None
                and active_offer.status == "pending"
                and not active_offer.is_expired(now=now_dt)
            ):
                return {
                    "action": "offer_pending",
                    "offer": active_offer.to_dict(),
                    "msg_id": msg_id,
                    "agent": clean_agent,
                    "route": route.to_dict(),
                }
            if not dry_run:
                route.active_offer_id = None

        all_sessions = self._iter_sessions_unlocked()
        live_agent_sessions = [
            s for s in all_sessions if s.agent == clean_agent and s.is_live(now=now_dt)
        ]
        live_by_id: Dict[str, SessionRecord] = {s.session_id: s for s in live_agent_sessions}
        attempted: Set[str] = set(route.attempted_sessions)

        # L1: Explicit target_session or agent#session_id in to/cc
        explicit_targets: List[str] = []
        raw_target = msg.get("target_session")
        if raw_target and str(raw_target).strip():
            explicit_targets.append(str(raw_target).strip())
        for addr in list(msg.get("to") or []) + list(msg.get("cc") or []):
            base_agent, addr_sid = parse_recipient_address(str(addr))
            if base_agent == clean_agent and addr_sid and addr_sid not in explicit_targets:
                explicit_targets.append(addr_sid)

        # Missing targets can belong to another machine. A live session
        # declining an offer can still delegate through the normal cascade.
        if explicit_targets and (len(explicit_targets) != 1 or explicit_targets[0] not in live_by_id):
            return {"action": "wait", "route_level": "L1_explicit",
                    "msg_id": msg_id, "agent": clean_agent,
                    "attempted_sessions": list(route.attempted_sessions)}
        for sid in explicit_targets:
            sess = live_by_id.get(sid)
            if sess is not None and sid not in attempted:
                return self._create_offer_unlocked(
                    session=sess,
                    route=route,
                    msg=msg,
                    route_level="L1_explicit",
                    route_reason=f"explicit session target {sid}",
                    offer_ttl_seconds=offer_ttl_seconds,
                    now_dt=now_dt,
                    dry_run=dry_run,
                )

        # L2: Strong Binding (owned_threads -> owned_plans -> legacy amail-monitor)
        eligible_workers = [
            s
            for s in live_agent_sessions
            if s.role == "worker" and s.session_id not in attempted
        ]

        def _worker_tie_key(s: SessionRecord) -> Tuple[int, str, str]:
            # Prefer idle (0 before 1), then most recent heartbeat, then session_id
            return (0 if s.state == "idle" else 1, s.last_heartbeat or "", s.session_id)

        def _pick_preferred(candidates: List[SessionRecord]) -> SessionRecord:
            # Sort: idle first, then newest heartbeat (descending), then session_id (ascending)
            idle_first = [s for s in candidates if s.state == "idle"]
            pool = idle_first if idle_first else candidates
            pool.sort(key=lambda s: s.session_id)
            pool.sort(key=lambda s: s.last_heartbeat or "", reverse=True)
            return pool[0]

        thread_owners = [s for s in eligible_workers if _owns_thread(s.owned_threads, thread_id)]
        if thread_owners:
            chosen = _pick_preferred(thread_owners)
            return self._create_offer_unlocked(
                session=chosen,
                route=route,
                msg=msg,
                route_level="L2_thread",
                route_reason=f"owns thread {thread_id}",
                offer_ttl_seconds=offer_ttl_seconds,
                now_dt=now_dt,
                dry_run=dry_run,
            )

        if plan_id:
            plan_owners = [s for s in eligible_workers if plan_id in s.owned_plans]
            if plan_owners:
                chosen = _pick_preferred(plan_owners)
                return self._create_offer_unlocked(
                    session=chosen,
                    route=route,
                    msg=msg,
                    route_level="L2_plan",
                    route_reason=f"owns plan {plan_id}",
                    offer_ttl_seconds=offer_ttl_seconds,
                    now_dt=now_dt,
                    dry_run=dry_run,
                )

        # Legacy amail-monitor --thread fallback delegation
        has_live_router_thread_owner = any(
            _owns_thread(s.owned_threads, thread_id) for s in live_agent_sessions
        )
        if not has_live_router_thread_owner:
            legacy_owned = monitor_owned_threads(
                self.store, clean_agent, now=now_dt.timestamp()
            )
            if thread_id in legacy_owned:
                return {
                    "action": "delegated_to_monitor",
                    "route_level": "L2_monitor",
                    "thread_id": thread_id,
                    "msg_id": msg_id,
                    "agent": clean_agent,
                }

        # L3: Contextual Match (workspace + keywords + idle tie-breaker)
        msg_repo = str(msg.get("repo") or "").strip()
        touched = msg.get("touched_files") or []
        haystack_parts = [
            str(msg.get("subject") or ""),
            str(msg.get("body") or ""),
            plan_id or "",
            " ".join(str(f) for f in touched),
        ]
        haystack = " ".join(haystack_parts).lower()

        best_scored: Optional[Tuple[int, str, str, SessionRecord, str]] = None
        for sess in eligible_workers:
            base_score = 0
            reasons: List[str] = []
            if msg_repo and sess.workspace and _workspace_matches(msg_repo, sess.workspace):
                base_score += 10
                reasons.append(f"workspace={sess.workspace}")

            matched_kws: List[str] = []
            seen_kws: Set[str] = set()
            for kw in sess.keywords:
                kw_lower = kw.strip().lower()
                if kw_lower and kw_lower not in seen_kws:
                    seen_kws.add(kw_lower)
                    if kw_lower in haystack:
                        matched_kws.append(kw_lower)
            if matched_kws:
                base_score += 4 * len(matched_kws)
                reasons.append(f"keywords={','.join(matched_kws)}")

            if base_score <= 0:
                continue

            total_score = base_score + (1 if sess.state == "idle" else 0)
            if sess.state == "idle":
                reasons.append("idle")

            reason_str = f"score={total_score} ({'; '.join(reasons)})"
            if best_scored is None:
                best_scored = (total_score, sess.last_heartbeat or "", sess.session_id, sess, reason_str)
            else:
                b_score, b_hb, b_sid, _b_sess, _b_reason = best_scored
                if (
                    total_score > b_score
                    or (total_score == b_score and (sess.last_heartbeat or "") > b_hb)
                    or (
                        total_score == b_score
                        and (sess.last_heartbeat or "") == b_hb
                        and sess.session_id < b_sid
                    )
                ):
                    best_scored = (
                        total_score,
                        sess.last_heartbeat or "",
                        sess.session_id,
                        sess,
                        reason_str,
                    )

        if best_scored is not None:
            _score, _hb, _sid, chosen, reason_str = best_scored
            return self._create_offer_unlocked(
                session=chosen,
                route=route,
                msg=msg,
                route_level="L3_context",
                route_reason=reason_str,
                offer_ttl_seconds=offer_ttl_seconds,
                now_dt=now_dt,
                dry_run=dry_run,
            )

        # L4: Router / Triage Session Fallback
        eligible_routers = [
            s
            for s in live_agent_sessions
            if s.role == "router" and s.session_id not in attempted
        ]
        if eligible_routers:
            chosen = _pick_preferred(eligible_routers)
            return self._create_offer_unlocked(
                session=chosen,
                route=route,
                msg=msg,
                route_level="L4_router_session",
                route_reason="router triage session fallback",
                offer_ttl_seconds=offer_ttl_seconds,
                now_dt=now_dt,
                dry_run=dry_run,
            )

        # L5: Unmatched Policy
        if unmatched_policy == "spawn" and not explicit_targets:
            return {
                "action": "spawn",
                "route_level": "L5_spawn",
                "msg_id": msg_id,
                "agent": clean_agent,
                "attempted_sessions": list(route.attempted_sessions),
            }
        return {
            "action": "wait",
            "route_level": "L5_wait",
            "msg_id": msg_id,
            "agent": clean_agent,
            "attempted_sessions": list(route.attempted_sessions),
        }

    def route_message(
        self,
        msg: Dict[str, Any],
        agent: str,
        offer_ttl_seconds: float = 60.0,
        unmatched_policy: str = "wait",
        now: Optional[Union[datetime, float, int]] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Compute (and persist, unless dry_run) the next route decision for (msg, agent)."""
        with self._guard(create_lock=not dry_run):
            return self._route_message_unlocked(
                msg=msg,
                agent=agent,
                offer_ttl_seconds=offer_ttl_seconds,
                unmatched_policy=unmatched_policy,
                now=now,
                dry_run=dry_run,
            )

    def triage_candidates(
        self,
        msg: Dict[str, Any],
        agent: str,
        now: Optional[Union[datetime, float, int]] = None,
    ) -> List[Dict[str, Any]]:
        """Return live worker sessions for agent not yet attempted for msg."""
        clean_agent = self.store._validate_agent_id(agent, field_name="agent")
        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            raise ValidationError("Message must contain a non-empty 'id'")
        now_dt = _coerce_now(now)

        with self._guard(create_lock=False):
            route = self._load_route_unlocked(msg_id, clean_agent)
            if route is not None:
                if route.accepted_by or route.spawned_fallback:
                    return []
                if route.active_offer_id:
                    active = self._load_offer_unlocked(route.active_offer_id)
                    if active is not None and active.status == "pending" and not active.is_expired(now=now_dt):
                        return []
            attempted: Set[str] = set(route.attempted_sessions) if route else set()
            candidates: List[Dict[str, Any]] = []
            for sess in self._iter_sessions_unlocked():
                if sess.agent != clean_agent or sess.role != "worker":
                    continue
                if sess.session_id in attempted:
                    continue
                if not sess.is_live(now=now_dt) and sess.wake_mode != "resume":
                    continue
                candidates.append(sess.to_dict(now=now_dt, include_liveness=True))
            candidates.sort(key=lambda s: str(s.get("session_id") or ""))
            return candidates

    def offer_to_session(
        self,
        msg: Dict[str, Any],
        agent: str,
        target_session: str,
        route_level: str = "L4_semantic_triage",
        route_reason: str = "",
        offer_ttl_seconds: float = 60.0,
        now: Optional[Union[datetime, float, int]] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Create a pending offer targeting a specific verified worker session."""
        clean_agent = self.store._validate_agent_id(agent, field_name="agent")
        clean_sid = _validate_session_id(target_session)
        if isinstance(offer_ttl_seconds, bool) or float(offer_ttl_seconds) <= 0:
            raise ValidationError(f"offer_ttl_seconds must be positive: {offer_ttl_seconds!r}")
        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            raise ValidationError("Message must contain a non-empty 'id'")
        thread_id = str(msg.get("thread_id") or msg_id).strip()
        raw_plan = msg.get("plan_id")
        plan_id = str(raw_plan).strip() if raw_plan and str(raw_plan).strip() else None
        now_dt = _coerce_now(now)

        with self._guard(create_lock=not dry_run):
            if not dry_run:
                self._expire_stale_offers_unlocked(now=now_dt)
            route = self._load_route_unlocked(msg_id, clean_agent)
            if route is None:
                route = RouteRecord(
                    msg_id=msg_id,
                    agent=clean_agent,
                    thread_id=thread_id,
                    plan_id=plan_id,
                    updated_at=_format_iso(now_dt),
                )
            if route.accepted_by:
                return {
                    "action": "already_accepted",
                    "session_id": route.accepted_by,
                    "msg_id": msg_id,
                    "agent": clean_agent,
                    "route": route.to_dict(),
                }
            if route.spawned_fallback:
                return {
                    "action": "already_spawned",
                    "msg_id": msg_id,
                    "agent": clean_agent,
                    "route": route.to_dict(),
                }
            if route.active_offer_id:
                active = self._load_offer_unlocked(route.active_offer_id)
                if active is not None and active.status == "pending" and not active.is_expired(now=now_dt):
                    return {
                        "action": "offer_pending",
                        "offer": active.to_dict(),
                        "msg_id": msg_id,
                        "agent": clean_agent,
                        "route": route.to_dict(),
                    }
                if not dry_run:
                    route.active_offer_id = None

            sess = self._load_session_unlocked(clean_sid)
            if sess is None:
                raise NotFoundError(f"Session not found: {clean_sid}")
            if sess.agent != clean_agent:
                raise ValidationError(
                    f"Session {clean_sid!r} belongs to agent {sess.agent!r}, not {clean_agent!r}"
                )
            if not sess.is_live(now=now_dt) and sess.wake_mode != "resume":
                raise ValidationError(f"Session {clean_sid!r} is stale")
            if clean_sid in route.attempted_sessions:
                raise ValidationError(
                    f"Session {clean_sid!r} was already attempted for message {msg_id}"
                )

            return self._create_offer_unlocked(
                session=sess,
                route=route,
                msg=msg,
                route_level=route_level,
                route_reason=(route_reason or "semantic triage selection").strip(),
                offer_ttl_seconds=offer_ttl_seconds,
                now_dt=now_dt,
                dry_run=dry_run,
            )

    def mark_route_spawned(
        self,
        msg_id: str,
        agent: str,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mark a message route as cold-spawned so subsequent polls do not re-spawn."""
        clean_msg_id = (msg_id or "").strip()
        if not clean_msg_id:
            raise ValidationError("msg_id must be non-empty")
        clean_agent = self.store._validate_agent_id(agent, field_name="agent")
        now_iso = utc_now_iso()

        with self._guard(create_lock=True):
            route = self._load_route_unlocked(clean_msg_id, clean_agent)
            if route is None:
                thread_id = clean_msg_id
                plan_id: Optional[str] = None
                try:
                    msg = self.store.read_message(clean_msg_id)
                    thread_id = str(msg.get("thread_id") or clean_msg_id)
                    plan_id = msg.get("plan_id") or None
                except AgentMailError:
                    pass
                route = RouteRecord(
                    msg_id=clean_msg_id,
                    agent=clean_agent,
                    thread_id=thread_id,
                    plan_id=plan_id,
                )
            route.spawned_fallback = True
            route.active_offer_id = None
            if session_id and str(session_id).strip():
                route.spawned_session_id = str(session_id).strip()
            route.updated_at = now_iso
            self._save_route_unlocked(route)
            return route.to_dict()

    # ------------------------------------------------------------------
    # Offer negotiation: Accept / Decline / Transfer
    # ------------------------------------------------------------------

    def accept_offer(
        self,
        offer_id: str,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Accept a pending offer, claim thread ownership, and return the full message."""
        now_dt = utc_now()
        now_iso = _format_iso(now_dt)

        with self._guard(create_lock=True):
            self._expire_stale_offers_unlocked(now=now_dt)
            offer, _path = self._resolve_offer_unlocked(offer_id)
            if offer.status != "pending":
                raise ValidationError(
                    f"Offer {offer.offer_id} is not pending (status={offer.status})"
                )

            eff_sid = offer.target_session
            if session_id is not None and str(session_id).strip():
                clean_sid = _validate_session_id(str(session_id))
                if clean_sid != offer.target_session:
                    raise ValidationError(
                        f"Offer {offer.offer_id} targets session {offer.target_session!r}, "
                        f"not {clean_sid!r}"
                    )
                eff_sid = clean_sid

            offer.status = "accepted"
            offer.decided_at = now_iso
            self._save_offer_unlocked(offer)

            session_dict: Optional[Dict[str, Any]] = None
            session = self._load_session_unlocked(eff_sid)
            if session is not None:
                if offer.thread_id and not _owns_thread(session.owned_threads, offer.thread_id):
                    session.owned_threads.append(offer.thread_id)
                session.last_heartbeat = now_iso
                self._save_session_unlocked(session)
                session_dict = session.to_dict(now=now_dt, include_liveness=True)

            route = self._load_route_unlocked(offer.msg_id, offer.agent)
            if route is None:
                route = RouteRecord(
                    msg_id=offer.msg_id,
                    agent=offer.agent,
                    thread_id=offer.thread_id,
                    plan_id=offer.plan_id,
                )
            route.accepted_by = eff_sid
            if route.active_offer_id == offer.offer_id:
                route.active_offer_id = None
            route.updated_at = now_iso
            self._save_route_unlocked(route)

        try:
            full_msg = self.store.read_message(offer.msg_id, agent_id=offer.agent)
        except AgentMailError:
            full_msg = dict(offer.msg_summary)

        return {
            "offer": offer.to_dict(),
            "session": session_dict,
            "message": full_msg,
        }

    def decline_offer(
        self,
        offer_id: str,
        session_id: Optional[str] = None,
        reason: str = "",
        offer_ttl_seconds: float = 60.0,
        unmatched_policy: str = "wait",
    ) -> Dict[str, Any]:
        """Decline a pending offer and immediately calculate the next route."""
        now_dt = utc_now()
        now_iso = _format_iso(now_dt)

        with self._guard(create_lock=True):
            self._expire_stale_offers_unlocked(now=now_dt)
            offer, _path = self._resolve_offer_unlocked(offer_id)
            if offer.status != "pending":
                raise ValidationError(
                    f"Offer {offer.offer_id} is not pending (status={offer.status})"
                )

            eff_sid = offer.target_session
            if session_id is not None and str(session_id).strip():
                clean_sid = _validate_session_id(str(session_id))
                if clean_sid != offer.target_session:
                    raise ValidationError(
                        f"Offer {offer.offer_id} targets session {offer.target_session!r}, "
                        f"not {clean_sid!r}"
                    )
                eff_sid = clean_sid

            offer.status = "declined"
            offer.decided_at = now_iso
            offer.decision_reason = (reason or "").strip()
            self._save_offer_unlocked(offer)

            route = self._load_route_unlocked(offer.msg_id, offer.agent)
            if route is None:
                route = RouteRecord(
                    msg_id=offer.msg_id,
                    agent=offer.agent,
                    thread_id=offer.thread_id,
                    plan_id=offer.plan_id,
                )
            if eff_sid not in route.attempted_sessions:
                route.attempted_sessions.append(eff_sid)
            if route.active_offer_id == offer.offer_id:
                route.active_offer_id = None
            route.updated_at = now_iso
            self._save_route_unlocked(route)

            try:
                full_msg = self.store.read_message(offer.msg_id, agent_id=offer.agent)
            except AgentMailError:
                full_msg = dict(offer.msg_summary)
                full_msg.setdefault("id", offer.msg_id)
                full_msg.setdefault("thread_id", offer.thread_id)
                full_msg.setdefault("plan_id", offer.plan_id)

            next_route = self._route_message_unlocked(
                msg=full_msg,
                agent=offer.agent,
                offer_ttl_seconds=offer_ttl_seconds,
                unmatched_policy=unmatched_policy,
                now=now_dt,
            )

            return {
                "offer": offer.to_dict(),
                "next_route": next_route,
            }

    def transfer_offer(
        self,
        offer_id: str,
        to_session: str,
        from_session: Optional[str] = None,
        reason: str = "",
        offer_ttl_seconds: float = 60.0,
    ) -> Dict[str, Any]:
        """Transfer a pending offer directly to another registered session."""
        clean_to = _validate_session_id(to_session)
        if isinstance(offer_ttl_seconds, bool) or float(offer_ttl_seconds) <= 0:
            raise ValidationError(f"offer_ttl_seconds must be positive: {offer_ttl_seconds!r}")

        now_dt = utc_now()
        now_iso = _format_iso(now_dt)

        with self._guard(create_lock=True):
            self._expire_stale_offers_unlocked(now=now_dt)
            offer, _path = self._resolve_offer_unlocked(offer_id)
            if offer.status != "pending":
                raise ValidationError(
                    f"Offer {offer.offer_id} is not pending (status={offer.status})"
                )

            eff_from = offer.target_session
            if from_session is not None and str(from_session).strip():
                clean_from = _validate_session_id(str(from_session))
                if clean_from != offer.target_session:
                    raise ValidationError(
                        f"Offer {offer.offer_id} targets session {offer.target_session!r}, "
                        f"not {clean_from!r}"
                    )
                eff_from = clean_from

            if clean_to == eff_from:
                raise ValidationError(f"Cannot transfer offer to the same session {clean_to!r}")

            target_sess = self._load_session_unlocked(clean_to)
            if target_sess is None:
                raise NotFoundError(f"Target session not found: {clean_to}")

            if not target_sess.is_live(now=now_dt) and target_sess.wake_mode != "resume":
                raise ValidationError(
                    f"Target session {clean_to!r} is stale and wake_mode is {target_sess.wake_mode!r}"
                )

            clean_reason = (reason or "").strip()
            offer.status = "transferred"
            offer.decided_at = now_iso
            offer.decision_reason = clean_reason
            offer.transferred_to = clean_to
            self._save_offer_unlocked(offer)

            route = self._load_route_unlocked(offer.msg_id, offer.agent)
            if route is None:
                route = RouteRecord(
                    msg_id=offer.msg_id,
                    agent=offer.agent,
                    thread_id=offer.thread_id,
                    plan_id=offer.plan_id,
                )
            if eff_from not in route.attempted_sessions:
                route.attempted_sessions.append(eff_from)

            route_reason = (
                f"transferred from {eff_from}: {clean_reason}"
                if clean_reason
                else f"transferred from {eff_from}"
            )
            expires_iso = _format_iso(now_dt + timedelta(seconds=float(offer_ttl_seconds)))
            new_offer = MailOffer(
                offer_id=generate_id(),
                msg_id=offer.msg_id,
                thread_id=offer.thread_id,
                plan_id=offer.plan_id,
                agent=target_sess.agent or offer.agent,
                target_session=clean_to,
                route_level="transfer",
                route_reason=route_reason,
                status="pending",
                created_at=now_iso,
                expires_at=expires_iso,
                msg_summary=dict(offer.msg_summary),
            )
            self._save_offer_unlocked(new_offer)

            if clean_to not in route.attempted_sessions:
                route.attempted_sessions.append(clean_to)
            route.active_offer_id = new_offer.offer_id
            route.updated_at = now_iso
            self._save_route_unlocked(route)

            return {
                "previous_offer": offer.to_dict(),
                "new_offer": new_offer.to_dict(),
                "target_session": target_sess.to_dict(now=now_dt, include_liveness=True),
            }

    # ------------------------------------------------------------------
    # Waiting loop & status
    # ------------------------------------------------------------------

    def wait_for_offers(
        self,
        session_id: str,
        interval: float = 1.5,
        timeout: float = 0.0,
        once: bool = True,
        sync_every: float = 0.0,
        on_offer: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """Block and heartbeat until pending offers arrive for session_id."""
        clean_sid = _validate_session_id(session_id)
        poll_interval = max(0.05, float(interval))
        timeout_val = float(timeout) if timeout else 0.0
        sync_interval = float(sync_every) if sync_every else 0.0

        # Fail fast if session does not exist
        self.heartbeat_session(clean_sid)

        deadline = (time.monotonic() + timeout_val) if timeout_val > 0 else None
        reported: Set[str] = set()
        collected: List[Dict[str, Any]] = []
        last_sync = 0.0

        try:
            while True:
                self.heartbeat_session(clean_sid)

                if sync_interval > 0 and (
                    last_sync == 0.0 or (time.monotonic() - last_sync) >= sync_interval
                ):
                    last_sync = time.monotonic()
                    try:
                        sync_store(
                            home=self.store.home,
                            pull_only=True,
                            node=self.store.node,
                        )
                    except (SyncError, AgentMailError, OSError):
                        pass

                pending = self.list_offers(session_id=clean_sid, status="pending")
                fresh = [o for o in pending if o["offer_id"] not in reported]
                for offer in fresh:
                    reported.add(offer["offer_id"])
                    collected.append(offer)
                    if on_offer is not None:
                        on_offer(offer)

                if once and fresh:
                    return fresh

                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return collected
                    time.sleep(min(poll_interval, remaining))
                else:
                    time.sleep(poll_interval)
        except KeyboardInterrupt:
            return collected

    def status(self, agent: Optional[str] = None) -> Dict[str, Any]:
        """Return router overview: live/stale sessions, pending offers, and recent routes."""
        filter_agent = agent.strip() if agent and agent.strip() else None
        now_dt = utc_now()

        with self._guard(create_lock=True):
            self._expire_stale_offers_unlocked(now=now_dt)
            sessions = self._iter_sessions_unlocked()
            offers = self._iter_offers_unlocked()
            routes = self._iter_routes_unlocked()

        live_sessions: List[Dict[str, Any]] = []
        stale_sessions: List[Dict[str, Any]] = []
        for s in sessions:
            if filter_agent and s.agent != filter_agent:
                continue
            item = s.to_dict(now=now_dt, include_liveness=True)
            if item["is_live"]:
                live_sessions.append(item)
            else:
                stale_sessions.append(item)
        live_sessions.sort(key=lambda s: (s["agent"], s["session_id"]))
        stale_sessions.sort(key=lambda s: (s["agent"], s["session_id"]))

        pending_offers: List[Dict[str, Any]] = []
        offer_counts: Dict[str, int] = {}
        for o in offers:
            if filter_agent and o.agent != filter_agent:
                continue
            offer_counts[o.status] = offer_counts.get(o.status, 0) + 1
            if o.status == "pending":
                pending_offers.append(o.to_dict())
        pending_offers.sort(key=lambda o: o["offer_id"])

        recent_routes: List[Dict[str, Any]] = []
        for r in routes:
            if filter_agent and r.agent != filter_agent:
                continue
            recent_routes.append(r.to_dict())
        recent_routes.sort(
            key=lambda r: (str(r.get("updated_at") or ""), str(r.get("msg_id") or "")),
            reverse=True,
        )

        return {
            "home": str(self.store.home),
            "router_dir": str(self.router_dir),
            "agent": filter_agent,
            "live_session_count": len(live_sessions),
            "stale_session_count": len(stale_sessions),
            "pending_offer_count": len(pending_offers),
            "offer_counts_by_status": offer_counts,
            "live_sessions": live_sessions,
            "stale_sessions": stale_sessions,
            "pending_offers": pending_offers,
            "recent_routes": recent_routes[:50],
        }
