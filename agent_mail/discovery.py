"""Automatic discovery of local Antigravity, Claude Code, and Codex windows.

Reads only local machine metadata (never synced to Git, internal mailbox only):
- Antigravity Desktop ConversationService/ListConversations (when inside Antigravity)
- Clawd Studio session tracker (~/.cache/agy-sessions.json)
- Claude Code project session logs (~/.claude/projects/*/*.jsonl)
- Codex rollout logs (~/.codex/sessions/**/*.jsonl)

Populates MailRouter with `auto-<agent>-<short_id>` sessions using `wake_mode="resume"`
so `amail watch` + semantic triage can route and wake existing windows without requiring
manual registration in every open window.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import urllib.error
import urllib.request

from .router import MailRouter, _clean_summary
from .store import AgentMailError

AUTO_PREFIX = "auto-"
DEFAULT_MAX_AGE_HOURS = 24.0
_WATCH_PROMPT_PREFIXES = (
    "You are agent `",
    "You are agent '",
    "[Mail]",
)

# Simple mtime-keyed cache so 5s watch polling never re-parses unchanged JSONL files.
_FILE_SUMMARY_CACHE: Dict[str, Tuple[float, str, str]] = {}


def _is_watch_generated(title: str, text: str) -> bool:
    t = (title or "").strip()
    b = (text or "").strip()
    if t.startswith("[Mail]"):
        return True
    return any(b.startswith(prefix) for prefix in _WATCH_PROMPT_PREFIXES)


def _collapse(text: Any, limit: int = 240) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _join_summary_parts(*parts: str) -> str:
    out: List[str] = []
    seen: Set[str] = set()
    flat_parts: List[str] = []
    for part in parts:
        for piece in str(part or "").split(" | "):
            cleaned = " ".join(piece.split())
            if cleaned:
                flat_parts.append(cleaned)
    for cleaned in flat_parts:
        key = cleaned.casefold()
        if key in seen:
            continue
        if any(key in existing or existing in key for existing in seen):
            if any(len(cleaned) > len(p) and p.casefold() in key for p in out):
                out = [p for p in out if p.casefold() not in key]
                seen = {p.casefold() for p in out}
            else:
                continue
        seen.add(key)
        out.append(cleaned)
    return _clean_summary(" | ".join(out))


def _extract_claude_jsonl_meta(path: Path) -> Tuple[str, str]:
    """Return (cwd, first_substantive_user_prompt) from a Claude Code JSONL transcript."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "", ""
    cache_key = f"cc:{path}"
    cached = _FILE_SUMMARY_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime:
        return cached[1], cached[2]

    cwd = ""
    first_user = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx > 120:
                    break
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    cwd = obj["cwd"].strip()
                if obj.get("type") == "user" and not first_user:
                    msg = obj.get("message") or {}
                    content = msg.get("content", "")
                    if isinstance(content, str):
                        text = " ".join(content.split())
                    elif isinstance(content, list):
                        text = " ".join(
                            str(item.get("text", ""))
                            for item in content
                            if isinstance(item, dict) and item.get("type") in (None, "text")
                        )
                        text = " ".join(text.split())
                    else:
                        text = ""
                    if (
                        text
                        and not text.startswith("<local-command")
                        and not text.startswith("<command-name")
                        and not text.startswith("<system-reminder")
                    ):
                        first_user = _collapse(text, 220)
                if cwd and first_user:
                    break
    except OSError:
        pass

    _FILE_SUMMARY_CACHE[cache_key] = (mtime, cwd, first_user)
    return cwd, first_user


def _extract_codex_jsonl_meta(path: Path) -> Tuple[str, str]:
    """Return (cwd, first_substantive_user_prompt) from a Codex rollout JSONL."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "", ""
    cache_key = f"codex:{path}"
    cached = _FILE_SUMMARY_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime:
        return cached[1], cached[2]

    cwd = ""
    first_user = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx > 150:
                    break
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if not cwd:
                    raw_cwd = payload.get("cwd") or obj.get("cwd")
                    if isinstance(raw_cwd, str) and raw_cwd.strip():
                        cwd = raw_cwd.strip()
                if not first_user:
                    # event_msg user_message or response_item message role=user
                    if obj.get("type") == "event_msg" and payload.get("type") == "user_message":
                        msg_text = str(payload.get("message") or "").strip()
                        if msg_text and not msg_text.startswith("# "):
                            first_user = _collapse(msg_text, 220)
                    elif obj.get("type") == "response_item" and payload.get("role") == "user":
                        parts = payload.get("content") or []
                        if isinstance(parts, list):
                            joined = " ".join(
                                str(p.get("text") or "")
                                for p in parts
                                if isinstance(p, dict)
                            )
                            joined = " ".join(joined.split())
                            if (
                                joined
                                and not joined.startswith("<environment_context")
                                and not joined.startswith("# AGENTS.md")
                                and not joined.startswith("<INSTRUCTIONS")
                            ):
                                first_user = _collapse(joined, 220)
                if cwd and first_user:
                    break
    except OSError:
        pass

    _FILE_SUMMARY_CACHE[cache_key] = (mtime, cwd, first_user)
    return cwd, first_user


def _fetch_agy_conversations(timeout: float = 4.0) -> Dict[str, Dict[str, Any]]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        return {}
    url = f"http://{addr.rstrip('/')}/product.v1.ConversationService/ListConversations"
    req = urllib.request.Request(
        url,
        data=json.dumps({"pageSize": 30, "includeArchived": False}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for item in data.get("conversations") or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if cid:
            out[cid] = item
    return out


def _index_claude_files(claude_projects_dir: Path) -> Dict[str, Path]:
    index: Dict[str, Path] = {}
    if not claude_projects_dir.is_dir():
        return index
    try:
        for path in claude_projects_dir.rglob("*.jsonl"):
            if "subagents" in path.parts:
                continue
            index[path.stem] = path
    except OSError:
        pass
    return index


def _find_codex_rollout(codex_sessions_dir: Path, thread_id: str) -> Optional[Path]:
    if not codex_sessions_dir.is_dir() or not thread_id:
        return None
    try:
        matches = list(codex_sessions_dir.rglob(f"*{thread_id}.jsonl"))
        return matches[0] if matches else None
    except OSError:
        return None


def discover_local_sessions(
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    agents: Optional[Iterable[str]] = None,
    include_agy_api: bool = True,
    tracker_path: Optional[Path] = None,
    claude_projects_dir: Optional[Path] = None,
    codex_sessions_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Discover recent local Antigravity, Claude Code, and Codex windows."""
    allowed_agents: Optional[Set[str]] = (
        {a.strip() for a in agents if a and a.strip()} if agents is not None else None
    )
    now_ts = time.time() if now is None else float(now)
    cutoff_ts = now_ts - max(0.1, float(max_age_hours)) * 3600.0

    home = Path.home()
    t_path = tracker_path if tracker_path is not None else (home / ".cache" / "agy-sessions.json")
    cc_dir = (
        claude_projects_dir
        if claude_projects_dir is not None
        else (home / ".claude" / "projects")
    )
    codex_dir = (
        codex_sessions_dir
        if codex_sessions_dir is not None
        else (home / ".codex" / "sessions")
    )

    cc_files = _index_claude_files(cc_dir) if (allowed_agents is None or "cc" in allowed_agents) else {}
    agy_api = (
        _fetch_agy_conversations()
        if (include_agy_api and (allowed_agents is None or "agy" in allowed_agents))
        else {}
    )

    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _upsert(
        agent: str,
        raw_id: str,
        *,
        label: str = "",
        workspace: str = "",
        summary: str = "",
        wake_mode: str = "resume",
        state: str = "idle",
        updated_at: float = 0.0,
        source: str = "",
    ) -> None:
        if allowed_agents is not None and agent not in allowed_agents:
            return
        if not raw_id:
            return
        if _is_watch_generated(label, summary):
            return
        if not (label.strip() or summary.strip() or workspace.strip()):
            return
        key = (agent, raw_id)
        existing = by_key.get(key)
        if existing is not None:
            merged_label = label.strip() or existing["label"]
            merged_ws = workspace.strip() or existing["workspace"]
            merged_summary = _join_summary_parts(existing["summary"], summary)
            merged_state = "busy" if ("busy" in (state, existing["state"])) else "idle"
            merged_ts = max(updated_at, existing["updated_at"])
            # Prefer explicit wait downgrade when cross-project agy isolation applies
            merged_wake = "wait" if ("wait" in (wake_mode, existing["wake_mode"])) else "resume"
            existing.update(
                label=merged_label,
                workspace=merged_ws,
                summary=merged_summary,
                wake_mode=merged_wake,
                state=merged_state,
                updated_at=merged_ts,
            )
            return
        short_id = "".join(ch for ch in raw_id if ch.isalnum())[:8].lower()
        by_key[key] = {
            "session_id": f"{AUTO_PREFIX}{agent}-{short_id}",
            "agent": agent,
            "label": _collapse(label, 120),
            "workspace": workspace.strip(),
            "summary": _clean_summary(summary),
            "wake_mode": wake_mode,
            "resume_id": raw_id,
            "state": state,
            "updated_at": updated_at,
            "source": source,
        }

    # 1. Clawd Studio tracker (~/.cache/agy-sessions.json)
    if t_path.is_file():
        try:
            raw_tracker = json.loads(t_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_tracker = {}
        tracked_sessions = (
            raw_tracker.get("sessions") if isinstance(raw_tracker, dict) else {}
        )
        if isinstance(tracked_sessions, dict):
            source_map = {"antigravity": "agy", "claude": "cc", "codex": "codex"}
            for entry in tracked_sessions.values():
                if not isinstance(entry, dict):
                    continue
                src = str(entry.get("source") or "").strip().lower()
                agent = source_map.get(src)
                if not agent:
                    continue
                if allowed_agents is not None and agent not in allowed_agents:
                    continue
                updated_at = float(entry.get("updatedAt") or 0.0)
                if updated_at and updated_at < cutoff_ts:
                    continue
                full_id = str(entry.get("id") or "").strip()
                raw_id = full_id.split(":", 1)[1] if ":" in full_id else full_id
                if not raw_id:
                    continue
                title = str(entry.get("title") or "").strip()
                task = str(entry.get("task") or entry.get("requestPreview") or "").strip()
                ws = str(entry.get("workspacePath") or entry.get("workspace") or "").strip()
                status = str(entry.get("status") or "").upper()
                state = "busy" if status in ("RUNNING", "BG_WAIT") else "idle"

                if _is_watch_generated(title, task):
                    continue

                extra_summary = ""
                if agent == "cc" and raw_id in cc_files:
                    cc_cwd, cc_first = _extract_claude_jsonl_meta(cc_files[raw_id])
                    if cc_cwd and not ws:
                        ws = cc_cwd
                    extra_summary = cc_first
                elif agent == "codex" and len(task) < 30:
                    rollout = _find_codex_rollout(codex_dir, raw_id)
                    if rollout is not None:
                        c_cwd, c_first = _extract_codex_jsonl_meta(rollout)
                        if c_cwd and not ws:
                            ws = c_cwd
                        extra_summary = c_first

                summary = _join_summary_parts(title, extra_summary, _collapse(task, 200))
                _upsert(
                    agent,
                    raw_id,
                    label=title,
                    workspace=ws,
                    summary=summary,
                    state=state,
                    updated_at=updated_at,
                    source="tracker",
                )

    # 2. Antigravity ConversationService/ListConversations
    caller_project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    for cid, conv in agy_api.items():
        ann = conv.get("annotations") or {}
        st = conv.get("state") or {}
        meta = conv.get("metadata") or {}
        title = str(ann.get("title") or "").strip()
        api_summary = str(st.get("summary") or "").strip()
        if _is_watch_generated(title, api_summary):
            continue
        run_state = str(st.get("runState") or "")
        state = "busy" if run_state == "RUN_STATE_RUNNING" else "idle"
        target_project_id = str(meta.get("projectId") or "").strip()
        # Antigravity agentapi send-message enforces same-project isolation.
        agy_wake = (
            "resume"
            if (caller_project_id and target_project_id and target_project_id == caller_project_id)
            else "wait"
        )
        summary = _join_summary_parts(title, _collapse(api_summary, 240))
        _upsert(
            "agy",
            cid,
            label=title,
            workspace="",
            summary=summary,
            wake_mode=agy_wake,
            state=state,
            updated_at=now_ts,
            source="agy-api",
        )

    # 3. Recent Claude Code JSONL transcripts not yet in tracker
    for sid, path in cc_files.items():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff_ts:
            continue
        cwd, first_user = _extract_claude_jsonl_meta(path)
        if not first_user or _is_watch_generated("", first_user):
            continue
        _upsert(
            "cc",
            sid,
            workspace=cwd,
            summary=first_user,
            state="idle",
            updated_at=mtime,
            source="claude-jsonl",
        )

    results = list(by_key.values())
    results.sort(key=lambda item: (item["agent"], -float(item.get("updated_at") or 0.0), item["session_id"]))
    return results


def sync_discovered_sessions(
    router: MailRouter,
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    ttl_seconds: float = 120.0,
    agents: Optional[Iterable[str]] = None,
    include_agy_api: bool = True,
    tracker_path: Optional[Path] = None,
    claude_projects_dir: Optional[Path] = None,
    codex_sessions_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Sync auto-discovered local windows into MailRouter without touching manual sessions."""
    if router.store.mailbox:
        return {"registered": [], "removed": [], "skipped": "external_mailbox"}

    discovered = discover_local_sessions(
        max_age_hours=max_age_hours,
        agents=agents,
        include_agy_api=include_agy_api,
        tracker_path=tracker_path,
        claude_projects_dir=claude_projects_dir,
        codex_sessions_dir=codex_sessions_dir,
    )

    active_auto_ids: Set[str] = set()
    registered: List[Dict[str, Any]] = []
    for item in discovered:
        sid = item["session_id"]
        active_auto_ids.add(sid)
        try:
            rec = router.register_session(
                agent=item["agent"],
                session_id=sid,
                label=item["label"],
                role="worker",
                workspace=item["workspace"],
                summary=item["summary"],
                wake_mode=item.get("wake_mode") or "resume",
                resume_id=item["resume_id"],
                state=item["state"],
                ttl_seconds=ttl_seconds,
            )
            registered.append(rec)
        except AgentMailError:
            continue

    # Prune vanished auto-* sessions (never touch manually registered sessions!)
    removed: List[str] = []
    allowed_set = {a.strip() for a in agents if a and a.strip()} if agents is not None else None
    for existing in router.list_sessions(include_stale=True):
        esid = str(existing.get("session_id") or "")
        eagent = str(existing.get("agent") or "")
        if not esid.startswith(AUTO_PREFIX):
            continue
        if allowed_set is not None and eagent not in allowed_set:
            continue
        if esid not in active_auto_ids:
            try:
                router.unregister_session(esid)
                removed.append(esid)
            except AgentMailError:
                continue

    return {
        "discovered_count": len(discovered),
        "registered": registered,
        "removed": removed,
    }
