"""Print one line per new unread message, for a Claude Code Monitor to wake a session.

The Claude desktop app cannot be driven from outside (`claude --desktop` takes no
prompt), so `amail watch` cannot deliver mail into a running desktop session.
Instead a session runs this under its Monitor tool: every stdout line becomes a
notification that wakes that same session.

Two modes:
- `--thread T`: the session that sent a message waits for replies in its own
  thread(s). While running it marks those threads as owned on this machine.
- no `--thread` (inbox mode): one session per agent takes all other new mail,
  skipping threads that a live `--thread` monitor owns. An owner mark goes stale
  when its monitor stops refreshing it, so a closed session's thread falls back
  to the inbox session.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional, Set

from .store import AgentMailError, MailStore
from .sync import sync_store

OWNER_STALE_SECONDS = 120.0


def format_event(msg: dict) -> str:
    return (
        f"[amail] {msg['id'][:12]} {msg['type']} {msg['from']} -> {','.join(msg['to'])}"
        f" thread={msg['thread_id'][:12]} | {msg['subject']}"
    )


def owner_dir(store: MailStore, agent: str) -> Path:
    # Under tmp/, which amail keeps out of git sync: ownership is per machine.
    return store.tmp_dir / "monitor" / agent


def mark_owned(store: MailStore, agent: str, thread_ids: Iterable[str]) -> None:
    directory = owner_dir(store, agent)
    directory.mkdir(parents=True, exist_ok=True)
    for thread_id in thread_ids:
        (directory / thread_id).touch()


def owned_threads(store: MailStore, agent: str, now: Optional[float] = None) -> Set[str]:
    directory = owner_dir(store, agent)
    if not directory.is_dir():
        return set()
    now = time.time() if now is None else now
    return {
        p.name for p in directory.iterdir()
        if now - p.stat().st_mtime < OWNER_STALE_SECONDS
    }


def resolve_threads(store: MailStore, agent: str, prefixes: Iterable[str]) -> List[str]:
    """Full thread IDs for the given ID prefixes, from the agent's mail (sent included)."""
    wanted = [p.strip().upper() for p in prefixes if p.strip()]
    full: Set[str] = set()
    for msg in store.list_inbox(agent, include_sent=True, include_archived=True, limit=0):
        for prefix in wanted:
            if msg["thread_id"].upper().startswith(prefix) or msg["id"].upper().startswith(prefix):
                full.add(msg["thread_id"])
    return sorted(full) or wanted


def new_messages(
    store: MailStore,
    agent: str,
    threads: Iterable[str],
    plan: Optional[str],
    seen: Set[str],
    skip_threads: Iterable[str] = (),
) -> List[dict]:
    """Unread messages for `agent` not yet in `seen`, oldest first; marks them seen."""
    thread_list = list(threads) or [None]
    skip = set(skip_threads)
    found = {}
    for thread in thread_list:
        for msg in store.list_inbox(agent, unread_only=True, plan_id=plan, thread_id=thread, limit=0):
            if msg["id"] not in seen and msg["thread_id"] not in skip:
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
        help="Only messages in this thread (ID or prefix; repeatable). Without it: inbox mode.",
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
    threads = resolve_threads(store, args.agent, args.thread) if args.thread else []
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
            if threads:
                mark_owned(store, args.agent, threads)
                skip: Set[str] = set()
            else:
                skip = owned_threads(store, args.agent)
            batch = new_messages(store, args.agent, threads, args.plan, seen, skip)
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
