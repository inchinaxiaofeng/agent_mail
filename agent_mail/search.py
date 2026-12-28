"""Zero-dependency incremental SQLite FTS5 search engine for Agent Mail.

Stores a disposable, never-Git-synced index at ``<store>/tmp/search.sqlite3``
so repeated searches and list requests never re-parse immutable ``messages/*.md``
files from disk. Supports structured query operators, multi-term AND matching
across fields, CJK 2-gram + 1-gram FTS5 indexing, thread grouping, pagination,
highlighted match snippets, and cheap ETag computation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .models import (
    MESSAGE_TYPES,
    REPLY_REQUIRED_TYPES,
    Message,
    parse_iso,
    utc_now,
)
from .store import (
    MailStore,
    ValidationError,
    _build_reply_lookup,
    _message_is_after,
    _recipient_matches_agent,
    message_requires_reply,
)

SCHEMA_VERSION = 2

TASK_TYPES: Tuple[str, ...] = ("handoff", "status", "decision")
VALID_VIEWS: Tuple[str, ...] = ("all", "inbox", "attention", "sent", "archived")
ATTENTION_TYPES: Set[str] = {"blocker", "question", "review.request"}

KNOWN_OPERATORS: Set[str] = {
    "from",
    "to",
    "with",
    "type",
    "plan",
    "repo",
    "branch",
    "thread",
    "is",
    "has",
    "after",
    "before",
}

_CJK_CHAR_CLASS = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_RUN_RE = re.compile(f"[{_CJK_CHAR_CLASS}]+")
_ALNUM_RUN_RE = re.compile(r"[A-Za-z0-9]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_CJK_LEFT_BOUNDARY_RE = re.compile(f"(?<=[A-Za-z0-9])(?=[{_CJK_CHAR_CLASS}])")
_CJK_RIGHT_BOUNDARY_RE = re.compile(f"(?<=[{_CJK_CHAR_CLASS}])(?=[A-Za-z0-9])")
_REL_TIME_RE = re.compile(r"^(\d+)([hdwm])$", re.IGNORECASE)
_RE_PREFIX_RE = re.compile(r"^(?:\s*re\s*[:：]\s*)+", re.IGNORECASE)

_DB_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: Dict[str, threading.Lock] = {}


def _lock_for_db(db_path: Path) -> threading.Lock:
    key = str(db_path.resolve())
    with _DB_LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DB_LOCKS[key] = lock
        return lock


@dataclass
class ParsedQuery:
    raw: str = ""
    from_agents: List[str] = field(default_factory=list)
    to_agents: List[str] = field(default_factory=list)
    with_agents: List[str] = field(default_factory=list)
    msg_types: List[str] = field(default_factory=list)
    plans: List[str] = field(default_factory=list)
    repos: List[str] = field(default_factory=list)
    branches: List[str] = field(default_factory=list)
    threads: List[str] = field(default_factory=list)
    states: List[str] = field(default_factory=list)  # unread, read, unreplied, replied, acked, unacked, archived, pending, attention
    has_flags: List[str] = field(default_factory=list)  # files, code, plan, refs
    after: Optional[datetime] = None
    before: Optional[datetime] = None
    terms: List[str] = field(default_factory=list)
    phrases: List[str] = field(default_factory=list)

    @property
    def has_text_terms(self) -> bool:
        return bool(self.terms or self.phrases)

    @property
    def is_empty(self) -> bool:
        return not (
            self.from_agents
            or self.to_agents
            or self.with_agents
            or self.msg_types
            or self.plans
            or self.repos
            or self.branches
            or self.threads
            or self.states
            or self.has_flags
            or self.after is not None
            or self.before is not None
            or self.terms
            or self.phrases
        )

    def all_highlight_terms(self) -> List[str]:
        raw_terms = [*self.phrases, *self.terms]
        seen: Set[str] = set()
        out: List[str] = []
        for t in sorted(raw_terms, key=len, reverse=True):
            low = t.lower()
            if not low or low in seen:
                continue
            seen.add(low)
            out.append(t)
        return out

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if self.from_agents:
            out["from"] = list(self.from_agents)
        if self.to_agents:
            out["to"] = list(self.to_agents)
        if self.with_agents:
            out["with"] = list(self.with_agents)
        if self.msg_types:
            out["type"] = list(self.msg_types)
        if self.plans:
            out["plan"] = list(self.plans)
        if self.repos:
            out["repo"] = list(self.repos)
        if self.branches:
            out["branch"] = list(self.branches)
        if self.threads:
            out["thread"] = list(self.threads)
        if self.states:
            out["is"] = list(self.states)
        if self.has_flags:
            out["has"] = list(self.has_flags)
        if self.after is not None:
            out["after"] = self.after.strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.before is not None:
            out["before"] = self.before.strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.terms:
            out["terms"] = list(self.terms)
        if self.phrases:
            out["phrases"] = list(self.phrases)
        return out


def _parse_date_bound(
    value: str,
    *,
    is_before: bool = False,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    low = raw.lower()
    current = now or utc_now()
    if low == "today":
        start = current.replace(hour=0, minute=0, second=0, microsecond=0)
        return start + timedelta(days=1) if is_before else start
    if low == "yesterday":
        start = (current - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return start + timedelta(days=1) if is_before else start

    rel = _REL_TIME_RE.match(low)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2).lower()
        if unit == "h":
            delta = timedelta(hours=amount)
        elif unit == "d":
            delta = timedelta(days=amount)
        elif unit == "w":
            delta = timedelta(weeks=amount)
        else:  # 'm' -> minutes if <= 120? wait, in date context 1m/3m could be months; treat 30d
            delta = timedelta(days=amount * 30)
        return current - delta

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if is_before:
                return dt + timedelta(days=1) - timedelta(microseconds=1)
            return dt
        except ValueError:
            return None

    try:
        return parse_iso(raw)
    except ValueError:
        return None


def _tokenize_raw_query(raw: str) -> List[Tuple[str, bool]]:
    """Split query into ``(token, was_quoted)`` preserving ``op:"value"`` and ``"phrase"``."""
    tokens: List[Tuple[str, bool]] = []
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i].isspace():
            i += 1
        if i >= n:
            break
        if raw[i] == '"':
            end = raw.find('"', i + 1)
            if end == -1:
                piece = raw[i + 1 :].strip()
                if piece:
                    tokens.append((piece, True))
                break
            piece = raw[i + 1 : end].strip()
            if piece:
                tokens.append((piece, True))
            i = end + 1
            continue

        start = i
        buf: List[str] = []
        while i < n and not raw[i].isspace():
            if raw[i] == '"':
                end = raw.find('"', i + 1)
                if end == -1:
                    buf.append(raw[i + 1 :])
                    i = n
                    break
                buf.append(raw[i + 1 : end])
                i = end + 1
            else:
                buf.append(raw[i])
                i += 1
        piece = "".join(buf).strip()
        if piece:
            tokens.append((piece, False))
        elif i == start:
            i += 1
    return tokens


def parse_search_query(raw: Optional[str], *, now: Optional[datetime] = None) -> ParsedQuery:
    text = (raw or "").strip()
    pq = ParsedQuery(raw=text)
    if not text:
        return pq

    for token, quoted in _tokenize_raw_query(text):
        if quoted:
            pq.phrases.append(token)
            continue

        if ":" in token:
            prefix, val = token.split(":", 1)
            op = prefix.strip().lower()
            val_clean = val.strip()
            if op in KNOWN_OPERATORS and val_clean:
                if op == "from":
                    pq.from_agents.append(val_clean)
                    continue
                if op == "to":
                    pq.to_agents.append(val_clean)
                    continue
                if op == "with":
                    pq.with_agents.append(val_clean)
                    continue
                if op == "type":
                    pq.msg_types.append(val_clean.lower())
                    continue
                if op == "plan":
                    pq.plans.append(val_clean)
                    continue
                if op == "repo":
                    pq.repos.append(val_clean)
                    continue
                if op == "branch":
                    pq.branches.append(val_clean)
                    continue
                if op == "thread":
                    pq.threads.append(val_clean)
                    continue
                if op == "is":
                    pq.states.append(val_clean.lower())
                    continue
                if op == "has":
                    pq.has_flags.append(val_clean.lower())
                    continue
                if op == "after":
                    dt = _parse_date_bound(val_clean, is_before=False, now=now)
                    if dt is not None:
                        pq.after = dt if pq.after is None or dt > pq.after else pq.after
                        continue
                if op == "before":
                    dt = _parse_date_bound(val_clean, is_before=True, now=now)
                    if dt is not None:
                        pq.before = dt if pq.before is None or dt < pq.before else pq.before
                        continue

        pq.terms.append(token)
    return pq


def _tokenize_for_fts(text: str) -> str:
    """Produce FTS5 unicode61 text with CJK 2-grams (+ trailing 1-gram) and boundary splits."""
    if not text:
        return ""
    separated = _CJK_LEFT_BOUNDARY_RE.sub(" ", text)
    separated = _CJK_RIGHT_BOUNDARY_RE.sub(" ", separated)
    camel_split = _CAMEL_BOUNDARY_RE.sub(" ", separated)

    extras: List[str] = []
    if camel_split != separated:
        extras.append(camel_split)

    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        if len(run) == 1:
            extras.append(run)
        else:
            for i in range(len(run) - 1):
                extras.append(run[i : i + 2])
            # Trailing 1-gram guarantees 1-char CJK prefix queries match the last char too.
            extras.append(run[-1])

    if not extras:
        return separated
    return separated + " " + " ".join(extras)


def _fts_clauses_for_term(term: str) -> List[str]:
    """Convert a single free-text term into safe FTS5 MATCH clauses."""
    clauses: List[str] = []
    for m in _CJK_RUN_RE.finditer(term):
        run = m.group(0)
        if len(run) == 1:
            clauses.append(f'"{run}"*')
        elif len(run) == 2:
            clauses.append(f'"{run}"')
        else:
            for i in range(len(run) - 1):
                clauses.append(f'"{run[i : i + 2]}"')
    for m in _ALNUM_RUN_RE.finditer(term):
        tok = m.group(0).lower()
        if tok:
            clauses.append(f'"{tok}"*')
    return clauses


def _agent_matches(target: str, pattern: str) -> bool:
    t = (target or "").strip().lower()
    p = (pattern or "").strip().lower()
    if not t or not p:
        return False
    if t == p:
        return True
    if t.startswith(p + "@") or t.endswith("@" + p) or t.split(":", 1)[0] == p:
        return True
    if len(p) >= 3 and p in t:
        return True
    return False


def _message_participants(msg: Message) -> List[str]:
    out = [msg.from_agent]
    out.extend(msg.to)
    out.extend(msg.cc)
    return out


def _searchable_meta(msg: Message) -> str:
    parts: List[str] = [
        msg.subject,
        msg.from_agent,
        msg.plan_id or "",
        msg.repo,
        msg.branch,
        msg.commit,
        *msg.to,
        *msg.cc,
        *msg.touched_files,
        *msg.refs,
    ]
    return "\n".join(p for p in parts if p)


def _searchable_full_lower(msg: Message) -> str:
    return (_searchable_meta(msg) + "\n" + msg.body).lower()


def _term_matches_text(term: str, haystack_lower: str) -> bool:
    low = term.lower()
    if not low:
        return True
    # Avoid noisy mid-word hits for 1-2 char ASCII tokens (e.g. "ts" inside "outputs"),
    # while still matching prefixes and CJK/ASCII boundaries ("Ts异常", "测试Ts").
    if len(low) <= 2 and low.isascii() and low.isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(low)}", haystack_lower) is not None
    return low in haystack_lower


def _text_terms_match_message(msg: Message, pq: ParsedQuery) -> bool:
    if not pq.has_text_terms:
        return True
    haystack = _searchable_full_lower(msg)
    for phrase in pq.phrases:
        if phrase.lower() not in haystack:
            return False
    for term in pq.terms:
        if not _term_matches_text(term, haystack):
            return False
    return True


def _has_code_content(msg: Message) -> bool:
    return bool(msg.touched_files or msg.commit or "```" in (msg.body or ""))


def _is_addressed_to(msg: Message, agent_id: str, agent_plans: Set[str]) -> bool:
    all_recipients = [*msg.to, *msg.cc]
    if any(_recipient_matches_agent(r, agent_id) for r in all_recipients):
        return True
    if "@" in agent_id:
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


def _message_flags(
    msg: Message,
    agent_id: str,
    read_ids: Set[str],
    acked_ids: Set[str],
    archived_ids: Set[str],
) -> Tuple[bool, bool, bool]:
    if msg.from_agent == agent_id and not any(
        _recipient_matches_agent(r, agent_id) for r in msg.to
    ):
        is_read = True
    else:
        is_read = msg.id in read_ids
    is_acked = msg.id in acked_ids
    is_archived = msg.id in archived_ids
    return is_read, is_acked, is_archived


def _needs_attention(
    msg: Message,
    agent_id: str,
    agent_plans: Set[str],
    is_read: bool,
    is_acked: bool,
    is_archived: bool,
    replies: Any = None,
) -> bool:
    if is_archived or (replies is not None and replies.is_replied(msg, agent_id)):
        return False
    if not _is_addressed_to(msg, agent_id, agent_plans):
        return False
    if not is_read:
        return True
    if (msg.expects_reply or msg.type in ATTENTION_TYPES) and not is_acked:
        return True
    return False


def _awaiting_other_reply(
    msg: Message,
    agent_id: str,
    thread_messages: Sequence[Message],
    direct_reply_senders: Dict[str, Set[str]],
) -> bool:
    """Return True if ``agent_id`` sent a reply-expecting message with no reply yet."""
    if msg.from_agent != agent_id:
        return False
    if not (msg.expects_reply or msg.type in REPLY_REQUIRED_TYPES):
        return False
    direct = direct_reply_senders.get(msg.id)
    if direct and any(sender != agent_id for sender in direct):
        return False
    for other in thread_messages:
        if other.from_agent != agent_id and not other.reply_to and _message_is_after(other, msg):
            return False
    return True


def build_match_snippet(
    msg: Message,
    highlight_terms: Sequence[str],
    max_chars: int = 120,
) -> Tuple[str, List[str]]:
    """Return ``(plain_snippet, matched_terms)`` centered on the earliest hit."""
    terms = [t for t in highlight_terms if t]
    body_flat = re.sub(r"\s+", " ", (msg.body or "").strip())
    if not terms:
        preview = body_flat[:max_chars]
        if len(body_flat) > max_chars:
            preview = preview.rstrip() + "…"
        return preview, []

    matched_terms: List[str] = []
    full_lower = _searchable_full_lower(msg)
    for t in terms:
        if t.lower() in full_lower:
            matched_terms.append(t)

    # Prefer centering a snippet inside body when a term hits body.
    body_lower = body_flat.lower()
    best_pos: Optional[int] = None
    best_len = 0
    for t in matched_terms:
        low = t.lower()
        if len(low) <= 2 and low.isascii() and low.isalnum():
            m = re.search(rf"(?<![a-z0-9]){re.escape(low)}", body_lower)
            idx = m.start() if m else -1
        else:
            idx = body_lower.find(low)
        if idx != -1 and (best_pos is None or idx < best_pos):
            best_pos = idx
            best_len = len(t)

    if best_pos is not None and body_flat:
        lead = max(18, (max_chars - best_len) // 3)
        start = max(0, best_pos - lead)
        end = min(len(body_flat), start + max_chars)
        if end - start < max_chars and start > 0:
            start = max(0, end - max_chars)
        snippet = body_flat[start:end].strip()
        if start > 0:
            snippet = "…" + snippet
        if end < len(body_flat):
            snippet = snippet + "…"
        return snippet, matched_terms

    # Otherwise check touched_files / repo / branch so user sees why it matched.
    for path in msg.touched_files:
        pl = path.lower()
        if any(t.lower() in pl for t in matched_terms):
            return f"文件: {path}"[:max_chars], matched_terms

    meta_bits: List[str] = []
    if msg.repo and any(t.lower() in msg.repo.lower() for t in matched_terms):
        meta_bits.append(f"仓库: {msg.repo}")
    if msg.branch and any(t.lower() in msg.branch.lower() for t in matched_terms):
        meta_bits.append(f"分支: {msg.branch}")
    if msg.plan_id and any(t.lower() in msg.plan_id.lower() for t in matched_terms):
        meta_bits.append(f"计划: {msg.plan_id}")
    if meta_bits:
        return " · ".join(meta_bits)[:max_chars], matched_terms

    preview = body_flat[:max_chars]
    if len(body_flat) > max_chars:
        preview = preview.rstrip() + "…"
    return preview, matched_terms


def matches_query_message(msg: Message, raw_query: str) -> bool:
    """Stateless single-message matcher (used for quarantined blobs & fallback)."""
    pq = parse_search_query(raw_query)
    if pq.is_empty:
        return True
    if pq.from_agents and not all(_agent_matches(msg.from_agent, p) for p in pq.from_agents):
        return False
    recips = [*msg.to, *msg.cc]
    if pq.to_agents and not all(any(_agent_matches(r, p) for r in recips) for p in pq.to_agents):
        return False
    participants = _message_participants(msg)
    if pq.with_agents and not all(any(_agent_matches(a, p) for a in participants) for p in pq.with_agents):
        return False
    if pq.msg_types:
        ok_type = False
        for t in pq.msg_types:
            if t == "tasks" and msg.type in TASK_TYPES:
                ok_type = True
            elif msg.type.lower() == t:
                ok_type = True
        if not ok_type:
            return False
    if pq.plans and not any((msg.plan_id or "").lower().startswith(p.lower()) for p in pq.plans):
        return False
    if pq.repos and not all(p.lower() in (msg.repo or "").lower() for p in pq.repos):
        return False
    if pq.branches and not all(p.lower() in (msg.branch or "").lower() for p in pq.branches):
        return False
    if pq.threads and not any((msg.thread_id or msg.id).lower().startswith(p.lower()) for p in pq.threads):
        return False
    if pq.has_flags:
        for flag in pq.has_flags:
            if flag in ("files", "file") and not msg.touched_files:
                return False
            if flag == "code" and not _has_code_content(msg):
                return False
            if flag == "plan" and not msg.plan_id:
                return False
            if flag in ("refs", "ref") and not msg.refs:
                return False
    if pq.after is not None or pq.before is not None:
        try:
            created_dt = parse_iso(msg.created_at)
        except ValueError:
            return False
        if pq.after is not None and created_dt < pq.after:
            return False
        if pq.before is not None and created_dt > pq.before:
            return False
    return _text_terms_match_message(msg, pq)


def _thread_subject(messages: Sequence[Message]) -> str:
    root = next((m for m in messages if m.id == (m.thread_id or m.id)), messages[0])
    cleaned = _RE_PREFIX_RE.sub("", root.subject or "").strip()
    return cleaned or root.subject or "（无主题）"


def _thread_participants(messages: Sequence[Message]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    candidates: List[str] = [m.from_agent for m in messages]
    for m in messages:
        for r in [*m.to, *m.cc]:
            if r == "all" or r.startswith("#") or r.startswith("all@") or r.endswith("@all"):
                continue
            candidates.append(r)
    for item in candidates:
        c = (item or "").strip()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


class SearchIndex:
    """Incremental SQLite FTS5 search index stored at ``<store>/tmp/search.sqlite3``."""

    def __init__(self, store: MailStore) -> None:
        self.store = store
        self.db_path = store.tmp_dir / "search.sqlite3"
        self._lock = _lock_for_db(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            # DELETE journal mode avoids lingering -wal/-shm handles on Windows temp cleanup.
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
        except Exception:
            conn.close()
            raise
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        if ver == SCHEMA_VERSION:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table')"
                ).fetchall()
            }
            if "messages" in tables and "messages_fts" in tables:
                return

        conn.executescript(
            """
            DROP TABLE IF EXISTS messages;
            DROP TABLE IF EXISTS messages_fts;
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                filename TEXT UNIQUE NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                thread_id TEXT NOT NULL,
                reply_to TEXT,
                from_agent TEXT NOT NULL,
                to_json TEXT NOT NULL,
                cc_json TEXT NOT NULL,
                subject TEXT NOT NULL,
                type TEXT NOT NULL,
                priority TEXT NOT NULL,
                expects_reply INTEGER NOT NULL,
                plan_id TEXT,
                repo TEXT NOT NULL,
                branch TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                touched_files_json TEXT NOT NULL,
                refs_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                node TEXT NOT NULL,
                target_session TEXT,
                body TEXT NOT NULL,
                body_preview TEXT NOT NULL,
                meta_lower TEXT NOT NULL,
                has_files INTEGER NOT NULL,
                has_code INTEGER NOT NULL
            );
            CREATE INDEX idx_messages_created ON messages(created_at DESC, id DESC);
            CREATE INDEX idx_messages_thread ON messages(thread_id);
            CREATE INDEX idx_messages_type ON messages(type);
            CREATE VIRTUAL TABLE messages_fts USING fts5(
                msg_id UNINDEXED,
                text_norm,
                tokenize='unicode61'
            );
            """
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()

    def _reset_corrupt_db(self) -> None:
        for suffix in ("", "-journal", "-wal", "-shm"):
            candidate = Path(str(self.db_path) + suffix)
            try:
                if candidate.exists():
                    candidate.unlink()
            except OSError:
                pass

    def _sync_conn(self, conn: sqlite3.Connection) -> Dict[str, int]:
        disk_files: Dict[str, Tuple[int, int, Path]] = {}
        msg_dir = self.store.messages_dir
        if msg_dir.exists():
            with os.scandir(msg_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".md") or not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    disk_files[entry.name] = (st.st_mtime_ns, st.st_size, Path(entry.path))

        existing: Dict[str, Tuple[int, int, str]] = {}
        for row in conn.execute("SELECT filename, mtime_ns, size, id FROM messages"):
            existing[row["filename"]] = (row["mtime_ns"], row["size"], row["id"])

        to_delete = [fname for fname in existing if fname not in disk_files]
        to_upsert = [
            fname
            for fname, (mt, sz, _p) in disk_files.items()
            if fname not in existing or existing[fname][:2] != (mt, sz)
        ]

        if not to_delete and not to_upsert:
            return {"indexed": 0, "deleted": 0, "total": len(existing)}

        indexed_count = 0
        with conn:
            for fname in to_delete:
                mid = existing[fname][2]
                conn.execute("DELETE FROM messages WHERE filename = ?", (fname,))
                conn.execute("DELETE FROM messages_fts WHERE msg_id = ?", (mid,))

            for fname in to_upsert:
                mt, sz, path = disk_files[fname]
                try:
                    msg = self.store._load_message_file(path)
                except Exception:
                    continue
                if fname in existing:
                    old_id = existing[fname][2]
                    conn.execute("DELETE FROM messages WHERE filename = ?", (fname,))
                    conn.execute("DELETE FROM messages_fts WHERE msg_id = ?", (old_id,))
                conn.execute("DELETE FROM messages_fts WHERE msg_id = ?", (msg.id,))

                meta_text = _searchable_meta(msg)
                fts_text = _tokenize_for_fts(meta_text + "\n" + msg.body)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO messages (
                        id, filename, mtime_ns, size, thread_id, reply_to,
                        from_agent, to_json, cc_json, subject, type, priority,
                        expects_reply, plan_id, repo, branch, commit_sha,
                        touched_files_json, refs_json, created_at, node,
                        target_session, body, body_preview, meta_lower,
                        has_files, has_code
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg.id,
                        fname,
                        mt,
                        sz,
                        msg.thread_id or msg.id,
                        msg.reply_to,
                        msg.from_agent,
                        json.dumps(msg.to, ensure_ascii=False),
                        json.dumps(msg.cc, ensure_ascii=False),
                        msg.subject,
                        msg.type,
                        msg.priority,
                        1 if msg.expects_reply else 0,
                        msg.plan_id,
                        msg.repo,
                        msg.branch,
                        msg.commit,
                        json.dumps(msg.touched_files, ensure_ascii=False),
                        json.dumps(msg.refs, ensure_ascii=False),
                        msg.created_at,
                        msg.node,
                        msg.target_session,
                        msg.body,
                        msg.body_preview(max_chars=180),
                        meta_text.lower(),
                        1 if msg.touched_files else 0,
                        1 if _has_code_content(msg) else 0,
                    ),
                )
                conn.execute(
                    "INSERT INTO messages_fts (msg_id, text_norm) VALUES (?, ?)",
                    (msg.id, fts_text),
                )
                indexed_count += 1

        total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        return {"indexed": indexed_count, "deleted": len(to_delete), "total": int(total)}

    def sync(self) -> Dict[str, int]:
        """Incrementally index any new/modified/deleted message files."""
        with self._lock:
            for attempt in range(2):
                conn: Optional[sqlite3.Connection] = None
                try:
                    conn = self._connect()
                    self._ensure_schema(conn)
                    return self._sync_conn(conn)
                except sqlite3.DatabaseError:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt == 0:
                        self._reset_corrupt_db()
                        continue
                    raise
                finally:
                    if conn is not None:
                        conn.close()
        return {"indexed": 0, "deleted": 0, "total": 0}

    def _row_to_message(self, row: sqlite3.Row, include_body: bool = False) -> Message:
        return Message(
            id=row["id"],
            from_agent=row["from_agent"],
            to=json.loads(row["to_json"]),
            cc=json.loads(row["cc_json"]),
            subject=row["subject"],
            type=row["type"],
            plan_id=row["plan_id"],
            thread_id=row["thread_id"],
            reply_to=row["reply_to"],
            priority=row["priority"],
            expects_reply=bool(row["expects_reply"]),
            repo=row["repo"],
            branch=row["branch"],
            commit=row["commit_sha"],
            touched_files=json.loads(row["touched_files_json"]),
            refs=json.loads(row["refs_json"]),
            created_at=row["created_at"],
            node=row["node"],
            target_session=row["target_session"],
            body=row["body"] if include_body else "",
        )

    def _candidate_ids_for_text(
        self, conn: sqlite3.Connection, pq: ParsedQuery
    ) -> Optional[Set[str]]:
        if not pq.has_text_terms:
            return None

        all_text_terms = [*pq.phrases, *pq.terms]
        fts_clauses: List[str] = []
        has_long_latin_term = False
        for t in all_text_terms:
            if any(len(m.group(0)) >= 3 for m in _ALNUM_RUN_RE.finditer(t)):
                has_long_latin_term = True
            fts_clauses.extend(_fts_clauses_for_term(t))

        if not fts_clauses:
            # Pure punctuation query: scan indexed bodies in SQLite (no .md disk reads)
            rows = conn.execute("SELECT id, meta_lower, body FROM messages").fetchall()
            hits: Set[str] = set()
            for row in rows:
                blob = (row["meta_lower"] + "\n" + row["body"]).lower()
                if all(t.lower() in blob for t in all_text_terms):
                    hits.add(row["id"])
            return hits

        fts_query = " ".join(fts_clauses)
        try:
            fts_ids = {
                row[0]
                for row in conn.execute(
                    "SELECT msg_id FROM messages_fts WHERE messages_fts MATCH ?",
                    (fts_query,),
                ).fetchall()
            }
        except sqlite3.OperationalError:
            fts_ids = set()

        # Also catch mid-word ASCII substrings (>=3 chars) in metadata (e.g. "xiaofeng" -> "agy@inchinaxiaofeng").
        if has_long_latin_term:
            conds = []
            params: List[Any] = []
            for t in all_text_terms:
                conds.append("INSTR(meta_lower, ?) > 0")
                params.append(t.lower())
            meta_ids = {
                row[0]
                for row in conn.execute(
                    f"SELECT id FROM messages WHERE {' AND '.join(conds)}", params
                ).fetchall()
            }
            fts_ids |= meta_ids

            # If mixed query (e.g. "xiaofeng 权限") where one term is mid-word meta and another is body:
            if len(all_text_terms) > 1:
                per_term_sets: List[Set[str]] = []
                for t in all_text_terms:
                    t_clauses = _fts_clauses_for_term(t)
                    t_ids: Set[str] = set()
                    if t_clauses:
                        try:
                            t_ids |= {
                                row[0]
                                for row in conn.execute(
                                    "SELECT msg_id FROM messages_fts WHERE messages_fts MATCH ?",
                                    (" ".join(t_clauses),),
                                ).fetchall()
                            }
                        except sqlite3.OperationalError:
                            pass
                    t_ids |= {
                        row[0]
                        for row in conn.execute(
                            "SELECT id FROM messages WHERE INSTR(meta_lower, ?) > 0",
                            (t.lower(),),
                        ).fetchall()
                    }
                    per_term_sets.append(t_ids)
                if per_term_sets:
                    intersected = set.intersection(*per_term_sets)
                    fts_ids |= intersected

            # Last-resort fallback for mid-word body substrings (e.g. searching "island" inside "glassisland"):
            if not fts_ids:
                conds = []
                params = []
                for t in all_text_terms:
                    conds.append("(INSTR(meta_lower, ?) > 0 OR INSTR(lower(body), ?) > 0)")
                    low = t.lower()
                    params.extend([low, low])
                fts_ids = {
                    row[0]
                    for row in conn.execute(
                        f"SELECT id FROM messages WHERE {' AND '.join(conds)}", params
                    ).fetchall()
                }

        return fts_ids

    def _load_pending_ids(self) -> Set[str]:
        queue = self.store.tmp_dir / "outbox.json"
        if not queue.is_file():
            return set()
        try:
            data = json.loads(queue.read_text(encoding="utf-8"))
            return set(data.keys()) if isinstance(data, dict) else set()
        except Exception:
            return set()

    def list_lightweight_messages(self) -> List[Message]:
        """Return all indexed messages without body text, synced incrementally."""
        with self._lock:
            conn: Optional[sqlite3.Connection] = None
            try:
                for attempt in range(2):
                    try:
                        conn = self._connect()
                        self._ensure_schema(conn)
                        self._sync_conn(conn)
                        break
                    except sqlite3.DatabaseError:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                            conn = None
                        if attempt == 0:
                            self._reset_corrupt_db()
                            continue
                        raise
                assert conn is not None
                rows = conn.execute(
                    """
                    SELECT id, thread_id, reply_to, from_agent, to_json, cc_json,
                           subject, type, priority, expects_reply, plan_id,
                           repo, branch, commit_sha, touched_files_json, refs_json,
                           created_at, node, target_session
                    FROM messages
                    ORDER BY created_at DESC, id DESC
                    """
                ).fetchall()
                return [self._row_to_message(row, include_body=False) for row in rows]
            finally:
                if conn is not None:
                    conn.close()

    def list_lightweight_with_previews(self) -> Tuple[List[Message], Dict[str, str]]:
        """Return lightweight indexed messages plus cached body_preview strings."""
        with self._lock:
            conn: Optional[sqlite3.Connection] = None
            try:
                for attempt in range(2):
                    try:
                        conn = self._connect()
                        self._ensure_schema(conn)
                        self._sync_conn(conn)
                        break
                    except sqlite3.DatabaseError:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                            conn = None
                        if attempt == 0:
                            self._reset_corrupt_db()
                            continue
                        raise
                assert conn is not None
                rows = conn.execute(
                    """
                    SELECT id, thread_id, reply_to, from_agent, to_json, cc_json,
                           subject, type, priority, expects_reply, plan_id,
                           repo, branch, commit_sha, touched_files_json, refs_json,
                           created_at, node, target_session, body_preview
                    FROM messages
                    ORDER BY created_at DESC, id DESC
                    """
                ).fetchall()
                msgs: List[Message] = []
                previews: Dict[str, str] = {}
                for row in rows:
                    m = self._row_to_message(row, include_body=False)
                    msgs.append(m)
                    previews[m.id] = row["body_preview"]
                return msgs, previews
            finally:
                if conn is not None:
                    conn.close()

    def fetch_bodies(self, msg_ids: Sequence[str]) -> Dict[str, str]:
        """Load full markdown bodies from SQLite for a bounded subset of IDs."""
        clean_ids = [mid for mid in msg_ids if mid]
        if not clean_ids:
            return {}
        with self._lock:
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = self._connect()
                self._ensure_schema(conn)
                out: Dict[str, str] = {}
                for i in range(0, len(clean_ids), 500):
                    chunk = clean_ids[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT id, body FROM messages WHERE id IN ({placeholders})",
                        chunk,
                    ).fetchall():
                        out[row["id"]] = row["body"]
                return out
            finally:
                if conn is not None:
                    conn.close()

    def search(
        self,
        agent: str,
        *,
        view: str = "all",
        unread: bool = False,
        plan_id: Optional[str] = None,
        msg_type: Optional[str] = None,
        from_agent: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        group_threads: bool = False,
        pending_ids: Optional[Set[str]] = None,
        auto_read_replied: bool = False,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        clean_view = (view or "all").strip().lower()
        if clean_view not in VALID_VIEWS:
            raise ValidationError(
                f"Invalid view {view!r}; expected one of {', '.join(VALID_VIEWS)}"
            )
        if msg_type is not None and msg_type != "tasks" and msg_type not in MESSAGE_TYPES:
            raise ValidationError(
                f"Invalid type {msg_type!r}; expected one of {MESSAGE_TYPES}"
            )
        if limit < 0:
            raise ValidationError("limit must be >= 0")
        if offset < 0:
            raise ValidationError("offset must be >= 0")

        pq = parse_search_query(q, now=now)
        pending = pending_ids if pending_ids is not None else self._load_pending_ids()
        read_ids, acked_ids, archived_ids = self.store._load_merged_cursor(agent)
        unread_overrides = self.store._load_unread_overrides(agent)
        agent_plans = self.store._plan_ids_for_agent(agent)

        with self._lock:
            conn: Optional[sqlite3.Connection] = None
            try:
                for attempt in range(2):
                    try:
                        conn = self._connect()
                        self._ensure_schema(conn)
                        self._sync_conn(conn)
                        break
                    except sqlite3.DatabaseError:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                            conn = None
                        if attempt == 0:
                            self._reset_corrupt_db()
                            continue
                        raise
                assert conn is not None

                candidate_ids = self._candidate_ids_for_text(conn, pq)

                # Load lightweight metadata rows (no body!) for reply lookup & view filtering.
                meta_rows = conn.execute(
                    """
                    SELECT id, thread_id, reply_to, from_agent, to_json, cc_json,
                           subject, type, priority, expects_reply, plan_id,
                           repo, branch, commit_sha, touched_files_json, refs_json,
                           created_at, node, target_session, body_preview,
                           has_files, has_code
                    FROM messages
                    ORDER BY created_at DESC, id DESC
                    """
                ).fetchall()

                all_msgs: List[Message] = []
                previews: Dict[str, str] = {}
                has_code_map: Dict[str, bool] = {}
                thread_counts: Dict[str, int] = {}
                threads_by_id: Dict[str, List[Message]] = {}
                direct_reply_senders: Dict[str, Set[str]] = {}

                for row in meta_rows:
                    m = self._row_to_message(row, include_body=False)
                    all_msgs.append(m)
                    previews[m.id] = row["body_preview"]
                    has_code_map[m.id] = bool(row["has_code"])
                    tid = m.thread_id or m.id
                    thread_counts[tid] = thread_counts.get(tid, 0) + 1
                    threads_by_id.setdefault(tid, []).append(m)
                    if m.reply_to:
                        direct_reply_senders.setdefault(m.reply_to, set()).add(m.from_agent)

                # Load full bodies ONLY for FTS candidates (to verify exact substring & snippets).
                bodies: Dict[str, str] = {}
                if candidate_ids is not None and candidate_ids:
                    cand_list = list(candidate_ids)
                    # Batch in chunks of 500 to stay well under SQLite variable limits.
                    for i in range(0, len(cand_list), 500):
                        chunk = cand_list[i : i + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        for row in conn.execute(
                            f"SELECT id, body FROM messages WHERE id IN ({placeholders})",
                            chunk,
                        ).fetchall():
                            bodies[row["id"]] = row["body"]
            finally:
                if conn is not None:
                    conn.close()

        reply_lookup = _build_reply_lookup(all_msgs)

        # Precompute per-message flags and view membership.
        msg_state: Dict[str, Tuple[bool, bool, bool, bool, bool, bool]] = {}
        # (is_read, is_acked, is_archived, is_replied, needs_reply, awaiting_reply)
        for m in all_msgs:
            is_read, is_acked, is_archived = _message_flags(
                m, agent, read_ids, acked_ids, archived_ids
            )
            is_replied = reply_lookup.is_replied(m, agent)
            if m.id in unread_overrides:
                is_read = False
            elif auto_read_replied and is_replied:
                is_read = True
            needs_reply = message_requires_reply(m, agent) and not is_replied
            tid = m.thread_id or m.id
            awaiting = _awaiting_other_reply(m, agent, threads_by_id[tid], direct_reply_senders)
            msg_state[m.id] = (is_read, is_acked, is_archived, is_replied, needs_reply, awaiting)

        explicit_archived = "archived" in pq.states

        def _in_view(m: Message) -> bool:
            is_read, is_acked, is_archived, _ir, _nr, _aw = msg_state[m.id]
            if clean_view == "all":
                return True if explicit_archived else (not is_archived)
            if clean_view == "inbox":
                if is_archived and not explicit_archived:
                    return False
                return _is_addressed_to(m, agent, agent_plans)
            if clean_view == "attention":
                return _needs_attention(
                    m, agent, agent_plans, is_read, is_acked, is_archived, reply_lookup
                )
            if clean_view == "sent":
                return m.from_agent == agent
            if clean_view == "archived":
                return is_archived
            return False

        def _matches_filters(m: Message, *, skip_with: bool = False) -> bool:
            is_read, is_acked, is_archived, is_replied, needs_reply, awaiting = msg_state[m.id]
            if plan_id and m.plan_id != plan_id:
                return False
            if msg_type:
                if msg_type == "tasks":
                    if m.type not in TASK_TYPES:
                        return False
                elif m.type != msg_type:
                    return False
            if from_agent and m.from_agent != from_agent:
                return False
            if unread and is_read:
                return False

            if pq.is_empty:
                return True

            if pq.from_agents and not all(_agent_matches(m.from_agent, p) for p in pq.from_agents):
                return False
            recips = [*m.to, *m.cc]
            if pq.to_agents and not all(any(_agent_matches(r, p) for r in recips) for p in pq.to_agents):
                return False
            if not skip_with and pq.with_agents:
                participants = _message_participants(m)
                if not all(any(_agent_matches(a, p) for a in participants) for p in pq.with_agents):
                    return False
            if pq.msg_types:
                ok_t = False
                for t in pq.msg_types:
                    if t == "tasks" and m.type in TASK_TYPES:
                        ok_t = True
                    elif m.type.lower() == t:
                        ok_t = True
                if not ok_t:
                    return False
            if pq.plans and not any((m.plan_id or "").lower().startswith(p.lower()) for p in pq.plans):
                return False
            if pq.repos and not all(p.lower() in (m.repo or "").lower() for p in pq.repos):
                return False
            if pq.branches and not all(p.lower() in (m.branch or "").lower() for p in pq.branches):
                return False
            if pq.threads and not any((m.thread_id or m.id).lower().startswith(p.lower()) for p in pq.threads):
                return False

            for st in pq.states:
                if st == "unread" and is_read:
                    return False
                elif st == "read" and not is_read:
                    return False
                elif st == "unreplied" and not (needs_reply or (awaiting and not is_acked)):
                    return False
                elif st == "replied" and not is_replied:
                    return False
                elif st == "acked" and not is_acked:
                    return False
                elif st == "unacked" and is_acked:
                    return False
                elif st == "archived" and not is_archived:
                    return False
                elif st == "pending" and m.id not in pending:
                    return False
                elif st == "attention" and not _needs_attention(
                    m, agent, agent_plans, is_read, is_acked, is_archived, reply_lookup
                ):
                    return False

            for flag in pq.has_flags:
                if flag in ("files", "file") and not m.touched_files:
                    return False
                elif flag == "code" and not has_code_map.get(m.id, False):
                    return False
                elif flag == "plan" and not m.plan_id:
                    return False
                elif flag in ("refs", "ref") and not m.refs:
                    return False

            if pq.after is not None or pq.before is not None:
                try:
                    created_dt = parse_iso(m.created_at)
                except ValueError:
                    return False
                if pq.after is not None and created_dt < pq.after:
                    return False
                if pq.before is not None and created_dt > pq.before:
                    return False

            if pq.has_text_terms:
                if candidate_ids is not None and m.id not in candidate_ids:
                    return False
                m_with_body = Message(
                    **{**m.__dict__, "body": bodies.get(m.id, "")}
                )
                if not _text_terms_match_message(m_with_body, pq):
                    return False
            return True

        highlight_terms = pq.all_highlight_terms()

        if group_threads:
            # Group view-eligible messages by thread_id, matching app.js conversationRows semantics.
            grouped: Dict[str, List[Message]] = {}
            for m in all_msgs:
                if not _in_view(m):
                    continue
                tid = m.thread_id or m.id
                grouped.setdefault(tid, []).append(m)

            thread_rows: List[Dict[str, Any]] = []
            for tid, group_desc in grouped.items():
                # group_desc is newest-first; chronological is oldest-first
                group_chrono = list(reversed(group_desc))
                # Find newest matching message in thread
                matched_msg: Optional[Message] = None
                for m in group_desc:
                    if _matches_filters(m):
                        matched_msg = m
                        break

                # Multi-participant thread convenience: if user specified multiple `with:`
                # agents that participated in different messages of the same thread.
                if matched_msg is None and len(pq.with_agents) >= 2:
                    all_people = _thread_participants(group_chrono)
                    if all(any(_agent_matches(a, p) for a in all_people) for p in pq.with_agents):
                        for m in group_desc:
                            if _matches_filters(m, skip_with=True):
                                matched_msg = m
                                break

                if matched_msg is None:
                    continue

                latest = group_chrono[-1]
                states_in_group = [msg_state[m.id] for m in group_chrono]
                t_is_read = all(s[0] for s in states_in_group)
                t_is_acked = all(s[1] for s in states_in_group)
                t_is_archived = all(s[2] for s in states_in_group)
                t_needs_reply = any(s[4] for s in states_in_group)
                t_is_replied = (not t_needs_reply) and any(
                    s[3] and not s[1] for s in states_in_group
                )

                summary = self.store._message_summary(
                    latest,
                    is_read=t_is_read,
                    is_acked=t_is_acked,
                    is_archived=t_is_archived,
                    is_replied=t_is_replied,
                    needs_reply=t_needs_reply,
                    include_body=False,
                )
                summary["subject"] = _thread_subject(group_chrono)
                summary["participants"] = _thread_participants(group_chrono)
                summary["body_preview"] = previews.get(latest.id, "")
                summary["reply_count"] = max(len(group_chrono), thread_counts.get(tid, 1))
                summary["pending"] = any(m.id in pending for m in group_chrono)

                if not pq.is_empty:
                    summary["matched_msg_id"] = matched_msg.id
                    summary["matched_from"] = matched_msg.from_agent
                    if pq.has_text_terms:
                        m_body = Message(
                            **{**matched_msg.__dict__, "body": bodies.get(matched_msg.id, "")}
                        )
                        snippet, hit_terms = build_match_snippet(m_body, highlight_terms)
                        summary["match_snippet"] = snippet
                        summary["match_terms"] = hit_terms
                    else:
                        summary["match_snippet"] = previews.get(matched_msg.id, "")[:120]
                        summary["match_terms"] = []

                thread_rows.append(summary)

            thread_rows.sort(key=lambda r: (r.get("created_at", ""), r.get("id", "")), reverse=True)
            total = len(thread_rows)
            sliced = thread_rows[offset : offset + limit] if limit > 0 else thread_rows[offset:]
            has_more = bool(limit > 0 and (offset + len(sliced)) < total)
            result: Dict[str, Any] = {
                "messages": sliced,
                "total": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
                "group_threads": True,
                "agent": agent,
                "view": clean_view,
            }
            if not pq.is_empty:
                result["parsed_query"] = pq.to_dict()
            return result

        # Flat message list mode (preserves exact legacy behavior when group_threads=False)
        matched_msgs: List[Message] = [
            m for m in all_msgs if _in_view(m) and _matches_filters(m)
        ]
        total = len(matched_msgs)
        page = matched_msgs[offset : offset + limit] if limit > 0 else matched_msgs[offset:]
        items: List[Dict[str, Any]] = []
        for m in page:
            is_read, is_acked, is_archived, is_replied, needs_reply, _aw = msg_state[m.id]
            summary = self.store._message_summary(
                m,
                is_read=is_read,
                is_acked=is_acked,
                is_archived=is_archived,
                is_replied=is_replied,
                needs_reply=needs_reply,
                include_body=False,
            )
            summary["body_preview"] = previews.get(m.id, "")
            summary["reply_count"] = thread_counts.get(m.thread_id or m.id, 1)
            if m.id in pending:
                summary["pending"] = True
            if not pq.is_empty:
                summary["matched_msg_id"] = m.id
                summary["matched_from"] = m.from_agent
                if pq.has_text_terms:
                    m_body = Message(**{**m.__dict__, "body": bodies.get(m.id, "")})
                    snippet, hit_terms = build_match_snippet(m_body, highlight_terms)
                    summary["match_snippet"] = snippet
                    summary["match_terms"] = hit_terms
                else:
                    summary["match_snippet"] = previews.get(m.id, "")[:120]
                    summary["match_terms"] = []
            items.append(summary)

        has_more = bool(limit > 0 and (offset + len(items)) < total)
        result = {
            "messages": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "group_threads": False,
            "agent": agent,
            "view": clean_view,
        }
        if not pq.is_empty:
            result["parsed_query"] = pq.to_dict()
        return result


def _dir_fingerprint(directory: Path) -> Tuple[int, int, int, str]:
    """Cheap directory content fingerprint (count, sum_mtime_ns, sum_size, max_name)."""
    if not directory.exists():
        return (0, 0, 0, "")
    count = 0
    sum_mtime = 0
    sum_size = 0
    max_name = ""
    try:
        with os.scandir(directory) as it:
            for entry in it:
                count += 1
                if entry.name > max_name:
                    max_name = entry.name
                try:
                    st = entry.stat()
                    sum_mtime += st.st_mtime_ns
                    sum_size += st.st_size
                except OSError:
                    pass
    except OSError:
        pass
    return (count, sum_mtime, sum_size, max_name)


def compute_store_etag(store: MailStore, scope_key: str) -> str:
    """Cheap ETag combining store revision, file fingerprints, and query key."""
    from .mailbox_api import revision

    rev = revision(store)
    msg_fp = _dir_fingerprint(store.messages_dir)
    cursor_fp = _dir_fingerprint(store.cursors_dir)
    plan_fp = _dir_fingerprint(store.plans_dir)
    claim_fp = _dir_fingerprint(store.claims_dir)
    reg_fp = _dir_fingerprint(store.registry_dir)
    uo_path = store.tmp_dir / "unread_overrides.json"
    try:
        uo_st = uo_path.stat()
        uo_fp = (uo_st.st_mtime_ns, uo_st.st_size)
    except OSError:
        uo_fp = (0, 0)
    raw = (
        f"{rev}|{msg_fp}|{cursor_fp}|{plan_fp}|{claim_fp}|{reg_fp}|{uo_fp}|{scope_key}"
    ).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:24]
    return f'W/"{digest}"'


def etag_matches(if_none_match: Optional[str], current_etag: str) -> bool:
    """RFC 9110 weak comparison for ``If-None-Match`` headers."""
    if not if_none_match or not current_etag:
        return False
    cleaned_current = current_etag.strip()
    if cleaned_current.startswith("W/"):
        cleaned_current = cleaned_current[2:].strip()
    for part in if_none_match.split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == cleaned_current:
            return True
    return False
