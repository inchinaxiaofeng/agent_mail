#!/usr/bin/env python3
"""Read-only macOS watchdog for Agent Mail (`agy` inbox + SLA desktop alerts).

Design invariants:
- Strictly read-only on `<home>/messages/` and `<home>/cursors/`.
- Persists runtime state only under `--state-dir` (`status.json`, `notify_state.json`).
- Safe AppleScript argument passing via `on run argv` (never interpolates mail content).
- Event-driven via macOS `kqueue` on `messages/` (and `cursors/` if present), with
  graceful fallback to periodic polling.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_mail.models import parse_iso, utc_now_iso
from agent_mail.store import MailStore, resolve_home

PRIORITY_RANK: Dict[str, int] = {
    "urgent": 0,
    "high": 1,
    "normal": 2,
    "low": 3,
}

IMMEDIATE_PRIORITIES = frozenset({"urgent", "high"})

APPLESCRIPT_NOTIFY = (
    "on run argv\n"
    "  display notification (item 3 of argv) "
    "with title (item 1 of argv) subtitle (item 2 of argv)\n"
    "end run"
)

LOGGER = logging.getLogger("agy_watchdog")


def _parse_timestamp(value: Any) -> Optional[float]:
    """Parse an ISO-8601 string or epoch number into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return parse_iso(cleaned).timestamp()
        except ValueError:
            try:
                return float(cleaned)
            except ValueError:
                return None
    return None


def _iso_from_ts(ts: float) -> str:
    dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _sanitize_single_line(text: str, max_len: int = 180) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def atomic_write_json(target: Path, data: Dict[str, Any]) -> None:
    """Atomically write JSON to ``target`` using a sibling ``.tmp`` file + ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_stale_accepted_offers(
    home: Path,
    agent_id: str,
    now_ts: float,
    accepted_sla_seconds: float = 900.0,
) -> Dict[str, Dict[str, Any]]:
    """Scan `<home>/tmp/router/offers/*.json` for accepted offers past SLA.

    Supports both the canonical `MailRouter` schema (`agent`, `decided_at`,
    `target_session`) and simplified offer fields (`agent_id`, `accepted_at`,
    `accepted_by`).
    """
    offers_dir = Path(home) / "tmp" / "router" / "offers"
    if not offers_dir.exists() or not offers_dir.is_dir():
        return {}

    latest_accepted: Dict[str, Tuple[float, Dict[str, Any]]] = {}
    for path in sorted(offers_dir.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        if raw.get("status") != "accepted":
            continue
        offer_agent = str(raw.get("agent") or raw.get("agent_id") or "").strip()
        if offer_agent != agent_id:
            continue
        msg_id = str(raw.get("msg_id") or "").strip()
        if not msg_id:
            continue

        accepted_ts = _parse_timestamp(
            raw.get("accepted_at")
            or raw.get("decided_at")
            or raw.get("updated_at")
            or raw.get("created_at")
        )
        if accepted_ts is None:
            continue

        prev = latest_accepted.get(msg_id)
        if prev is None or accepted_ts >= prev[0]:
            latest_accepted[msg_id] = (accepted_ts, raw)

    stale: Dict[str, Dict[str, Any]] = {}
    threshold = float(accepted_sla_seconds)
    for msg_id, (accepted_ts, raw) in latest_accepted.items():
        accepted_age = max(0.0, float(now_ts) - accepted_ts)
        if accepted_age >= threshold:
            accepted_by = (
                str(raw.get("accepted_by") or raw.get("target_session") or "").strip()
                or None
            )
            stale[msg_id] = {
                "offer_id": str(raw.get("offer_id") or ""),
                "msg_id": msg_id,
                "agent_id": agent_id,
                "accepted_by": accepted_by,
                "accepted_at": raw.get("accepted_at") or raw.get("decided_at") or "",
                "accepted_age_seconds": round(accepted_age, 1),
            }
    return stale


def scan_pending(
    store: MailStore,
    agent_id: str,
    now_ts: float,
    accepted_sla_seconds: float = 900.0,
) -> List[Dict[str, Any]]:
    """Read-only scan of pending unacked inbox messages and stale accepted offers."""
    inbox = store.list_inbox(agent_id, unacked_only=True, limit=200)
    stale_offers = load_stale_accepted_offers(
        store.home,
        agent_id,
        now_ts=now_ts,
        accepted_sla_seconds=accepted_sla_seconds,
    )

    items: List[Dict[str, Any]] = []
    for msg in inbox:
        msg_id = str(msg.get("id") or "")
        created_ts = _parse_timestamp(msg.get("created_at"))
        age_seconds = (
            round(max(0.0, float(now_ts) - created_ts), 1)
            if created_ts is not None
            else 0.0
        )
        needs_reply = bool(msg.get("needs_reply", False))
        stale_offer = stale_offers.get(msg_id)
        stale_accepted = stale_offer is not None
        accepted_by = stale_offer["accepted_by"] if stale_offer else None

        item: Dict[str, Any] = {
            "id": msg_id,
            "type": str(msg.get("type") or "note"),
            "from": str(msg.get("from") or ""),
            "subject": str(msg.get("subject") or ""),
            "priority": str(msg.get("priority") or "normal"),
            "created_at": str(msg.get("created_at") or ""),
            "thread_id": str(msg.get("thread_id") or msg_id),
            "plan_id": msg.get("plan_id"),
            "expects_reply": bool(msg.get("expects_reply", False)),
            "is_read": bool(msg.get("is_read", False)),
            "is_acked": bool(msg.get("is_acked", False)),
            "is_replied": bool(msg.get("is_replied", False)),
            "needs_reply": needs_reply,
            "kind": "needs_reply" if needs_reply else "unacked",
            "age_seconds": age_seconds,
            "stale_accepted": stale_accepted,
            "accepted_by": accepted_by,
        }
        if stale_offer is not None:
            item["accepted_age_seconds"] = stale_offer["accepted_age_seconds"]
        items.append(item)

    items.sort(
        key=lambda it: (
            0 if it["needs_reply"] else 1,
            PRIORITY_RANK.get(it["priority"], PRIORITY_RANK["normal"]),
            -it["age_seconds"],
            it["id"],
        )
    )
    return items


def compute_due_alerts(
    items: Sequence[Dict[str, Any]],
    notify_state: Dict[str, Any],
    now_ts: float,
    sla_seconds: float,
    repeat_seconds: float,
    max_reminders: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Determine which pending items are due for alerts and prune closed IDs.

    Returns ``(due_alerts, next_notify_state)`` without mutating ``notify_state``.
    """
    due_alerts: List[Dict[str, Any]] = []
    next_state: Dict[str, Any] = {}
    now = float(now_ts)
    sla = float(sla_seconds)
    repeat = float(repeat_seconds)
    max_rem = int(max_reminders)

    for item in items:
        msg_id = str(item.get("id") or "")
        if not msg_id:
            continue

        prev = notify_state.get(msg_id)
        if not isinstance(prev, dict):
            prev = None

        count = int(prev.get("count", 0)) if prev else 0
        last_notified_at = float(prev.get("last_notified_at", 0.0)) if prev else 0.0
        first_notified_at = float(prev.get("first_notified_at", now)) if prev else now
        stale_notified = bool(prev.get("stale_accepted_notified", False)) if prev else False

        priority = str(item.get("priority") or "normal")
        effective_sla = 0.0 if priority in IMMEDIATE_PRIORITIES else sla
        age = float(item.get("age_seconds", 0.0))
        stale_accepted = bool(item.get("stale_accepted", False))

        alert_reason: Optional[str] = None
        if max_rem > 0:
            if stale_accepted and not stale_notified:
                alert_reason = "stale_accepted"
            elif count == 0 and age >= effective_sla:
                alert_reason = (
                    "immediate_priority" if priority in IMMEDIATE_PRIORITIES else "sla"
                )
            elif count > 0 and count < max_rem and (now - last_notified_at) >= repeat:
                alert_reason = "repeat"

        if alert_reason is not None:
            new_count = count + 1
            alert = dict(item)
            alert["alert_reason"] = alert_reason
            alert["reminder_count"] = new_count
            due_alerts.append(alert)
            next_state[msg_id] = {
                "count": new_count,
                "first_notified_at": first_notified_at if prev else now,
                "last_notified_at": now,
                "stale_accepted_notified": stale_notified or stale_accepted,
                "last_reason": alert_reason,
            }
        elif prev is not None:
            next_state[msg_id] = {
                "count": count,
                "first_notified_at": first_notified_at,
                "last_notified_at": last_notified_at,
                "stale_accepted_notified": stale_notified,
                "last_reason": str(prev.get("last_reason") or ""),
            }

    return due_alerts, next_state


def format_notification(
    agent_id: str, due_alerts: Sequence[Dict[str, Any]]
) -> Tuple[str, str, str]:
    """Build ``(title, subtitle, body)`` for a macOS notification."""
    top = due_alerts[0]
    count = len(due_alerts)
    stale_count = sum(1 for a in due_alerts if a.get("stale_accepted"))
    needs_reply_count = sum(1 for a in due_alerts if a.get("needs_reply"))

    if stale_count > 0:
        title = f"Agent Mail ({agent_id}) 接单超时"
    elif needs_reply_count > 0:
        title = f"Agent Mail ({agent_id}) 待回复"
    else:
        title = f"Agent Mail ({agent_id}) 待处理"

    short_id = str(top.get("id") or "")[:12]
    msg_type = str(top.get("type") or "note")
    sender = str(top.get("from") or "?")
    accepted_by = top.get("accepted_by")

    if count == 1:
        extra = f" · session={accepted_by}" if top.get("stale_accepted") and accepted_by else ""
        subtitle = _sanitize_single_line(
            f"[{msg_type}] {sender} · {short_id}{extra}", max_len=120
        )
        body = _sanitize_single_line(str(top.get("subject") or "(无主题)"), max_len=180)
    else:
        subtitle = _sanitize_single_line(
            f"共 {count} 封到期（{needs_reply_count} 封待回复）· 首条 {short_id}",
            max_len=120,
        )
        body = _sanitize_single_line(
            f"[{msg_type}] {sender}: {top.get('subject') or '(无主题)'}",
            max_len=180,
        )
    return title, subtitle, body


def send_macos_notification(title: str, subtitle: str, body: str) -> bool:
    """Send a macOS notification safely using `osascript` argv passing."""
    if sys.platform != "darwin":
        return False
    osascript = "/usr/bin/osascript"
    if not os.path.exists(osascript):
        return False

    cmd = [
        osascript,
        "-e",
        APPLESCRIPT_NOTIFY,
        "--",
        _sanitize_single_line(title, max_len=120),
        _sanitize_single_line(subtitle, max_len=120),
        _sanitize_single_line(body, max_len=200),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        LOGGER.exception("Failed to send macOS notification")
        return False


def run_once(
    store: MailStore,
    agent_id: str,
    state_dir: Path,
    *,
    now_ts: Optional[float] = None,
    sla_seconds: float = 60.0,
    repeat_seconds: float = 1800.0,
    max_reminders: int = 6,
    accepted_sla_seconds: float = 900.0,
    dry_run: bool = False,
    notifier: Callable[[str, str, str], bool] = send_macos_notification,
) -> Dict[str, Any]:
    """Execute one scan-and-notify cycle and atomically write status/state files."""
    current_ts = time.time() if now_ts is None else float(now_ts)
    notify_state_path = Path(state_dir) / "notify_state.json"
    status_path = Path(state_dir) / "status.json"

    prev_notify_state = load_json_file(notify_state_path)
    items = scan_pending(
        store,
        agent_id,
        now_ts=current_ts,
        accepted_sla_seconds=accepted_sla_seconds,
    )
    due_alerts, next_notify_state = compute_due_alerts(
        items,
        prev_notify_state,
        now_ts=current_ts,
        sla_seconds=sla_seconds,
        repeat_seconds=repeat_seconds,
        max_reminders=max_reminders,
    )

    notification_record: Optional[Dict[str, Any]] = None
    if due_alerts:
        title, subtitle, body = format_notification(agent_id, due_alerts)
        notification_record = {
            "title": title,
            "subtitle": subtitle,
            "body": body,
            "count": len(due_alerts),
            "msg_ids": [a["id"] for a in due_alerts],
            "dry_run": bool(dry_run),
            "sent": False,
        }
        if dry_run:
            LOGGER.info(
                "[dry-run] notification title=%r subtitle=%r body=%r",
                title,
                subtitle,
                body,
            )
        else:
            sent = bool(notifier(title, subtitle, body))
            notification_record["sent"] = sent
            LOGGER.info(
                "notification sent=%s count=%d title=%r subtitle=%r",
                sent,
                len(due_alerts),
                title,
                subtitle,
            )

    if not dry_run:
        atomic_write_json(notify_state_path, next_notify_state)

    needs_reply_count = sum(1 for it in items if it["needs_reply"])
    stale_accepted_count = sum(1 for it in items if it["stale_accepted"])
    status: Dict[str, Any] = {
        "agent": agent_id,
        "home": str(store.home),
        "state_dir": str(state_dir),
        "scanned_at": _iso_from_ts(current_ts),
        "scanned_ts": round(current_ts, 3),
        "dry_run": bool(dry_run),
        "pending_count": len(items),
        "needs_reply_count": needs_reply_count,
        "unacked_only_count": len(items) - needs_reply_count,
        "stale_accepted_count": stale_accepted_count,
        "due_alert_count": len(due_alerts),
        "items": items,
        "due_alerts": due_alerts,
        "notification": notification_record,
    }
    atomic_write_json(status_path, status)
    return status


class _StopSignal:
    def __init__(self) -> None:
        self.requested = False

    def handle(self, signum: int, _frame: Any) -> None:
        LOGGER.info("Received signal %s; shutting down", signum)
        self.requested = True


def _interruptible_sleep(seconds: float, stop: _StopSignal, step: float = 0.2) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while not stop.requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(step, remaining))


def _wait_kqueue_dirs(
    dirs: Sequence[Path],
    timeout_seconds: float,
    stop: _StopSignal,
) -> bool:
    """Wait for write/rename/delete events on existing directories via kqueue.

    Returns True if a filesystem event fired, False on timeout/stop/unavailable.
    """
    existing = [d for d in dirs if d.exists() and d.is_dir()]
    if not existing or not hasattr(select, "kqueue"):
        _interruptible_sleep(timeout_seconds, stop)
        return False

    fds: List[int] = []
    try:
        for directory in existing:
            fds.append(os.open(str(directory), os.O_RDONLY))
        with closing(select.kqueue()) as kq:
            fflags = (
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_RENAME
                | select.KQ_NOTE_DELETE
                | select.KQ_NOTE_REVOKE
            )
            changelist = [
                select.kevent(
                    fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=fflags,
                )
                for fd in fds
            ]
            kq.control(changelist, 0, 0)

            deadline = time.monotonic() + max(0.1, float(timeout_seconds))
            while not stop.requested:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                slice_timeout = min(1.0, remaining)
                try:
                    events = kq.control(None, len(fds), slice_timeout)
                except InterruptedError:
                    continue
                if events:
                    return True
            return False
    except OSError:
        LOGGER.debug("kqueue unavailable for %s; falling back to polling", existing)
        _interruptible_sleep(timeout_seconds, stop)
        return False
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def serve_forever(
    store: MailStore,
    agent_id: str,
    state_dir: Path,
    *,
    poll_interval: float = 60.0,
    sla_seconds: float = 60.0,
    repeat_seconds: float = 1800.0,
    max_reminders: int = 6,
    accepted_sla_seconds: float = 900.0,
    dry_run: bool = False,
    debounce_seconds: float = 1.0,
    notifier: Callable[[str, str, str], bool] = send_macos_notification,
) -> None:
    """Run the watchdog daemon loop until SIGTERM/SIGINT."""
    stop = _StopSignal()
    signal.signal(signal.SIGTERM, stop.handle)
    signal.signal(signal.SIGINT, stop.handle)

    watch_dirs = [store.messages_dir, store.cursors_dir]
    LOGGER.info(
        "agy_watchdog started agent=%s home=%s state_dir=%s poll=%.1fs sla=%.1fs",
        agent_id,
        store.home,
        state_dir,
        poll_interval,
        sla_seconds,
    )

    while not stop.requested:
        try:
            run_once(
                store,
                agent_id,
                state_dir,
                sla_seconds=sla_seconds,
                repeat_seconds=repeat_seconds,
                max_reminders=max_reminders,
                accepted_sla_seconds=accepted_sla_seconds,
                dry_run=dry_run,
                notifier=notifier,
            )
        except Exception:
            LOGGER.exception("Watchdog scan cycle failed")

        if stop.requested:
            break

        triggered = _wait_kqueue_dirs(watch_dirs, poll_interval, stop)
        if triggered and not stop.requested and debounce_seconds > 0:
            _interruptible_sleep(debounce_seconds, stop)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Agent Mail watchdog for agy with macOS SLA alerts."
    )
    parser.add_argument(
        "--home",
        default=None,
        help="Agent Mail home directory (default: $AGENT_MAIL_HOME or ~/.agent_mail)",
    )
    parser.add_argument(
        "--agent",
        default="agy",
        help="Target agent ID to monitor (default: agy)",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Directory for watchdog status/state JSON (default: <home>/tmp/agy-watchdog)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=60.0,
        help="Fallback poll interval in seconds (default: 60.0)",
    )
    parser.add_argument(
        "--sla-seconds",
        type=float,
        default=60.0,
        help="Delay before first alert for normal/low priority mail (default: 60.0)",
    )
    parser.add_argument(
        "--repeat-seconds",
        type=float,
        default=1800.0,
        help="Minimum interval between repeat reminders (default: 1800.0)",
    )
    parser.add_argument(
        "--max-reminders",
        type=int,
        default=6,
        help="Maximum reminders per message (default: 6)",
    )
    parser.add_argument(
        "--accepted-sla-seconds",
        type=float,
        default=900.0,
        help="Age threshold in seconds for stale accepted router offers (default: 900.0)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan cycle and exit 0",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not invoke osascript; record notifications that would be sent",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print scan result JSON to stdout (with --once)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    home = resolve_home(args.home)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else (home / "tmp" / "agy-watchdog")
    )
    store = MailStore(home=home)

    if args.once:
        result = run_once(
            store,
            args.agent,
            state_dir,
            sla_seconds=args.sla_seconds,
            repeat_seconds=args.repeat_seconds,
            max_reminders=args.max_reminders,
            accepted_sla_seconds=args.accepted_sla_seconds,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    serve_forever(
        store,
        args.agent,
        state_dir,
        poll_interval=args.poll_interval,
        sla_seconds=args.sla_seconds,
        repeat_seconds=args.repeat_seconds,
        max_reminders=args.max_reminders,
        accepted_sla_seconds=args.accepted_sla_seconds,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
