"""Print one line per new unread message, for a Claude Code Monitor to wake a session.

The Claude desktop app cannot be driven from outside (`claude --desktop` takes no
prompt), so `amail watch` cannot deliver a reply into a running desktop session.
Instead, the session that sent a handoff runs this under its Monitor tool: every
stdout line becomes a notification that wakes that same session.
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Iterable, List, Optional, Set

from .store import AgentMailError, MailStore
from .sync import sync_store


def format_event(msg: dict) -> str:
    return (
        f"[amail] {msg['id'][:12]} {msg['type']} {msg['from']} -> {','.join(msg['to'])}"
        f" thread={msg['thread_id'][:12]} | {msg['subject']}"
    )


def new_messages(
    store: MailStore,
    agent: str,
    threads: Iterable[str],
    plan: Optional[str],
    seen: Set[str],
) -> List[dict]:
    """Unread messages for `agent` not yet in `seen`, oldest first; marks them seen."""
    thread_list = list(threads) or [None]
    found = {}
    for thread in thread_list:
        for msg in store.list_inbox(agent, unread_only=True, plan_id=plan, thread_id=thread, limit=0):
            if msg["id"] not in seen:
                found[msg["id"]] = msg
    seen.update(found)
    return sorted(found.values(), key=lambda m: m["id"])


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="amail-monitor",
        description="Print one line per new unread message (for Claude Code's Monitor tool).",
    )
    parser.add_argument("--as", dest="agent", required=True, help="Agent whose inbox to watch")
    parser.add_argument(
        "--thread", action="append", default=[],
        help="Only messages in this thread (ID or prefix; repeatable)",
    )
    parser.add_argument("--plan", help="Only messages linked to this plan")
    parser.add_argument("--interval", type=float, default=3.0, help="Local poll interval, seconds")
    parser.add_argument(
        "--sync-every", type=float, default=60.0,
        help="Pull the git remote every N seconds (0 = never)",
    )
    parser.add_argument("--once", action="store_true", help="Exit after the first batch of events")
    parser.add_argument("--home", help="Mailbox store path")
    args = parser.parse_args(argv)

    store = MailStore(home=args.home)
    seen: Set[str] = set()
    last_sync = 0.0
    while True:
        if args.sync_every > 0 and time.monotonic() - last_sync >= args.sync_every:
            last_sync = time.monotonic()
            try:
                sync_store(home=store.home, pull_only=True)
            except Exception as exc:  # network down etc.: keep watching local mail
                print(f"amail-monitor: sync failed: {exc}", file=sys.stderr, flush=True)
        try:
            batch = new_messages(store, args.agent, args.thread, args.plan, seen)
        except AgentMailError as exc:
            print(f"amail-monitor: {exc}", file=sys.stderr, flush=True)
            return 2
        for msg in batch:
            print(format_event(msg), flush=True)
        if batch and args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
