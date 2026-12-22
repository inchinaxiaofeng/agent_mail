#!/usr/bin/env python3
"""Antigravity lifecycle hook for Agent Mail (`SessionStart`, `PreInvocation`, `Stop`).

Follows Antigravity's strict camelCase protojson hook contract:
- Reads hook payload JSON from stdin.
- Fail-open on any error: outputs `{"decision": "allow"}` for `Stop` and `{}`
  for other events, always exiting with code 0.
- Strictly read-only on `<home>/messages/` and `<home>/cursors/`.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Set

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.models import utc_now_iso
from agent_mail.store import MailStore, resolve_home

PRIORITY_RANK: Dict[str, int] = {
    "urgent": 0,
    "high": 1,
    "normal": 2,
    "low": 3,
}

HIGH_PRIORITIES = frozenset({"urgent", "high"})
STATE_FILENAME = ".amail_hook_state.json"
MAX_TRANSCRIPT_TAIL_BYTES = 512 * 1024


def _state_file_path(payload: Dict[str, Any]) -> Optional[Path]:
    raw_dir = payload.get("artifactDirectoryPath")
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None
    return Path(raw_dir).expanduser() / "scratch" / STATE_FILENAME


def _load_reported_ids(state_path: Optional[Path]) -> Set[str]:
    if state_path is None or not state_path.exists():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return set()
        raw_ids = data.get("reported_ids")
        if not isinstance(raw_ids, list):
            return set()
        return {str(mid) for mid in raw_ids if isinstance(mid, str) and mid}
    except Exception:
        return set()


def _save_reported_ids(state_path: Optional[Path], reported_ids: Sequence[str]) -> None:
    if state_path is None:
        return
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = (
            state_path.parent
            / f".{state_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
        )
        data = {
            "reported_ids": sorted(set(str(mid) for mid in reported_ids if mid)),
            "updated_at": utc_now_iso(),
        }
        rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, state_path)
    except Exception:
        # Fail-open: never break the hook if scratch dir is unavailable.
        pass


def _sort_messages(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        items,
        key=lambda m: (
            0
            if (
                bool(m.get("needs_reply"))
                or str(m.get("priority") or "normal") in HIGH_PRIORITIES
            )
            else 1,
            0 if bool(m.get("needs_reply")) else 1,
            PRIORITY_RANK.get(str(m.get("priority") or "normal"), PRIORITY_RANK["normal"]),
            str(m.get("created_at") or ""),
            str(m.get("id") or ""),
        ),
    )


def _format_summary_line(msg: Dict[str, Any]) -> str:
    short_id = str(msg.get("id") or "")[:12]
    msg_type = str(msg.get("type") or "note")
    sender = str(msg.get("from") or "?")
    subject = " ".join(str(msg.get("subject") or "").split())
    tags: List[str] = []
    if msg.get("needs_reply"):
        tags.append("待回复")
    prio = str(msg.get("priority") or "normal")
    if prio in HIGH_PRIORITIES:
        tags.append(prio)
    suffix = f" ({', '.join(tags)})" if tags else ""
    return f"- {short_id} [{msg_type}] {sender} | {subject}{suffix}"


def _build_banner(
    agent_id: str,
    items: Sequence[Dict[str, Any]],
    *,
    max_items: int,
    header: str,
) -> str:
    shown = list(items[: max(1, int(max_items))])
    lines = [header]
    for msg in shown:
        lines.append(_format_summary_line(msg))
    remaining = len(items) - len(shown)
    if remaining > 0:
        lines.append(f"- … 另有 {remaining} 封未列出")
    lines.append(
        f"提示：查看收件箱 `amail inbox --as {agent_id} --unacked`；"
        f"回复并确认 `amail reply <id> --from {agent_id} --ack`。"
    )
    return "\n".join(lines)


def _inject_system_message(text: str) -> Dict[str, Any]:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": text,
                }
            }
        ]
    }


def handle_session_start(
    payload: Dict[str, Any],
    store: MailStore,
    agent_id: str,
    max_items: int = 5,
) -> Dict[str, Any]:
    """Handle `SessionStart`: inject a concise pending-mail banner if inbox is non-empty."""
    items = store.list_inbox(agent_id, unacked_only=True, limit=50)
    state_path = _state_file_path(payload)
    if not items:
        if state_path is not None and state_path.exists():
            _save_reported_ids(state_path, [])
        return {}

    ordered = _sort_messages(items)
    _save_reported_ids(state_path, [str(m.get("id") or "") for m in ordered])

    needs_reply_count = sum(1 for m in ordered if m.get("needs_reply"))
    unacked_only_count = len(ordered) - needs_reply_count
    header = (
        f"[AgentMail] {agent_id} 收件箱有 {len(ordered)} 封未确认邮件"
        f"（待回复 {needs_reply_count} / 未确认 {unacked_only_count}）："
    )
    banner = _build_banner(agent_id, ordered, max_items=max_items, header=header)
    return _inject_system_message(banner)


def handle_pre_invocation(
    payload: Dict[str, Any],
    store: MailStore,
    agent_id: str,
    max_items: int = 5,
) -> Dict[str, Any]:
    """Handle `PreInvocation`: once per turn (invocationNum==0), alert on newly arrived mail."""
    if payload.get("invocationNum", 0) != 0:
        return {}

    items = store.list_inbox(agent_id, unacked_only=True, limit=50)
    state_path = _state_file_path(payload)
    if not items:
        if state_path is not None and state_path.exists():
            _save_reported_ids(state_path, [])
        return {}

    ordered = _sort_messages(items)
    reported_ids = _load_reported_ids(state_path)
    new_items = [m for m in ordered if str(m.get("id") or "") not in reported_ids]
    if not new_items:
        return {}

    all_current_ids = [str(m.get("id") or "") for m in ordered]
    _save_reported_ids(state_path, all_current_ids)

    needs_reply_count = sum(1 for m in new_items if m.get("needs_reply"))
    header = (
        f"[AgentMail 新来信] {agent_id} 新增 {len(new_items)} 封未确认邮件"
        f"（其中 {needs_reply_count} 封待回复）："
    )
    banner = _build_banner(agent_id, new_items, max_items=max_items, header=header)
    return _inject_system_message(banner)


def _read_transcript_tail(
    transcript_path: Any,
    max_bytes: int = MAX_TRANSCRIPT_TAIL_BYTES,
) -> str:
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return ""
    path = Path(transcript_path).expanduser()
    if not path.exists() or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read(max_bytes)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


HOOK_BANNER_MARKERS = ("[AgentMail]", "[AgentMail 新来信]", "[AgentMail 闭环检查]")


def _extract_transcript_tokens(transcript_text: str) -> Set[str]:
    """Extract uppercased alphanumeric tokens while ignoring this hook's own injected banners."""
    kept_chunks: List[str] = []
    in_plain_banner = False
    for raw_line in transcript_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            in_plain_banner = False
            continue
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except Exception:
                obj = None
            if isinstance(obj, dict):
                if obj.get("type") == "SYSTEM_MESSAGE":
                    content = str(obj.get("content") or "")
                    if any(marker in content for marker in HOOK_BANNER_MARKERS):
                        continue
                kept_chunks.append(stripped)
                continue
        if any(marker in stripped for marker in HOOK_BANNER_MARKERS):
            in_plain_banner = True
            continue
        if in_plain_banner:
            if "提示：查看收件箱" in stripped:
                in_plain_banner = False
            continue
        kept_chunks.append(stripped)
    if not kept_chunks:
        return set()
    return set(re.findall(r"[0-9A-Z]+", "\n".join(kept_chunks).upper()))


def handle_stop(
    payload: Dict[str, Any],
    store: MailStore,
    agent_id: str,
) -> Dict[str, Any]:
    """Handle `Stop`: block once if this session touched an unreplied+unacked mail."""
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {"decision": "allow"}
    if payload.get("fullyIdle") is False:
        return {"decision": "allow"}
    if payload.get("continuationActive") is True:
        return {"decision": "allow"}

    pending = store.list_inbox(
        agent_id,
        unacked_only=True,
        unreplied_only=True,
        limit=50,
    )
    if not pending:
        return {"decision": "allow"}

    transcript_text = _read_transcript_tail(payload.get("transcriptPath"))
    if not transcript_text:
        return {"decision": "allow"}

    transcript_tokens = _extract_transcript_tokens(transcript_text)
    matched: List[Dict[str, Any]] = []
    for msg in pending:
        full_id = str(msg.get("id") or "").strip()
        if not full_id:
            continue
        full_upper = full_id.upper()
        short_upper = full_id[:12].upper()
        if full_upper in transcript_tokens or short_upper in transcript_tokens:
            matched.append(msg)

    if not matched:
        return {"decision": "allow"}

    short_ids = [str(m.get("id") or "")[:12] for m in matched]
    short_list = ", ".join(short_ids)
    sample_id = short_ids[0]
    reason = (
        f"[AgentMail 闭环检查] 本会话涉及待回复邮件（{short_list}），"
        f"但线程中尚未检测到 {agent_id} 的回复。"
        f"请先用 amail reply {sample_id} --from {agent_id} --ack "
        f"或 mail_send(reply_to=..., ack_reply_to=true) 发回信，"
        f"或确认无需回复后向用户说明。"
    )
    return {
        "decision": "continue",
        "reason": reason,
    }


def dispatch_hook(
    payload: Dict[str, Any],
    store: MailStore,
    agent_id: str = "agy",
    max_items: int = 5,
    event_override: Optional[str] = None,
) -> Dict[str, Any]:
    event_name = (event_override or str(payload.get("hookEventName") or "")).strip()
    if event_name == "SessionStart":
        return handle_session_start(payload, store, agent_id, max_items=max_items)
    if event_name == "PreInvocation":
        return handle_pre_invocation(payload, store, agent_id, max_items=max_items)
    if event_name == "Stop":
        return handle_stop(payload, store, agent_id)
    return {}


def _fail_open_output(event_hint: Optional[str]) -> Dict[str, Any]:
    if event_hint == "Stop":
        return {"decision": "allow"}
    return {}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Antigravity lifecycle hook for Agent Mail."
    )
    parser.add_argument(
        "--home",
        default=None,
        help="Agent Mail home directory (default: $AGENT_MAIL_HOME or ~/.agent_mail)",
    )
    parser.add_argument(
        "--agent",
        default="agy",
        help="Target agent ID (default: agy)",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=5,
        help="Max pending mail items shown in injected banner (default: 5)",
    )
    parser.add_argument(
        "--event",
        default=None,
        help="Optional hook event name override (SessionStart, PreInvocation, Stop)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    event_hint: Optional[str] = None
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        event_hint = args.event

        raw_stdin = sys.stdin.read()
        if not raw_stdin.strip():
            print(json.dumps(_fail_open_output(event_hint), ensure_ascii=False))
            return 0

        payload = json.loads(raw_stdin)
        if not isinstance(payload, dict):
            print(json.dumps(_fail_open_output(event_hint), ensure_ascii=False))
            return 0

        if not event_hint:
            raw_event = payload.get("hookEventName")
            if isinstance(raw_event, str) and raw_event.strip():
                event_hint = raw_event.strip()

        store = MailStore(home=resolve_home(args.home))
        result = dispatch_hook(
            payload,
            store,
            agent_id=args.agent,
            max_items=args.max_items,
            event_override=args.event,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception:
        print(json.dumps(_fail_open_output(event_hint), ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
