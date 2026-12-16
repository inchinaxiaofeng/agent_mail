"""Print one line per new unread message, for a Claude Code Monitor to wake a session.

The Claude desktop app cannot be driven from outside (`claude --desktop` takes no
prompt), so `amail watch` cannot deliver mail into a running desktop session.
Instead a session runs this under its Monitor tool: every stdout line becomes a
notification that wakes that same session.

A message counts as new until this agent acks it, so another session reading it
(the Web UI, `mail_read --mark-read`) cannot hide it. Each message is reported
once per mode: reported IDs are kept on disk, so re-arming the Monitor does not
report them again. On the first run of a mode, messages already read count as
reported, so switching from the old unread-based rule does not replay history.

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


def notified_path(store: MailStore, agent: str, threads: Iterable[str]) -> Path:
    """Where one mode records the IDs it has reported (separate from owner marks)."""
    key = "inbox" if not list(threads) else "thread-" + "-".join(sorted(threads))
    return store.tmp_dir / "monitor-notified" / agent / key


def load_notified(path: Path) -> Optional[Set[str]]:
    """Reported IDs, or None when this mode has never run here."""
    if not path.exists():
        return None
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def record_notified(path: Path, msg_ids: Iterable[str]) -> None:
    ids = list(msg_ids)
    if not ids:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("".join(f"{i}\n" for i in ids))


def candidates(
    store: MailStore,
    agent: str,
    threads: Iterable[str],
    plan: Optional[str],
    skip_threads: Iterable[str] = (),
) -> List[dict]:
    """This agent's unacked messages in scope, oldest first."""
    thread_list = list(threads) or [None]
    skip = set(skip_threads)
    found = {}
    for thread in thread_list:
        for msg in store.list_inbox(agent, plan_id=plan, thread_id=thread, limit=0):
            if not msg["is_acked"] and msg["thread_id"] not in skip:
                found[msg["id"]] = msg
    return sorted(found.values(), key=lambda m: m["id"])


def new_messages(
    store: MailStore,
    agent: str,
    threads: Iterable[str],
    plan: Optional[str],
    seen: Set[str],
    skip_threads: Iterable[str] = (),
) -> List[dict]:
    """Unacked messages not yet in `seen`, oldest first; adds them to `seen`."""
    batch = [m for m in candidates(store, agent, threads, plan, skip_threads) if m["id"] not in seen]
    seen.update(m["id"] for m in batch)
    return batch


SYNC_FAILURES_BEFORE_REPORT = 3


class Puller:
    """Pull the remote, reporting failure only once it persists.

    Every output line wakes the session (Monitors usually run with 2>&1), and a
    flaky network drops single pulls often. So one line is printed when pulls
    have failed SYNC_FAILURES_BEFORE_REPORT times in a row, and nothing more
    until a pull succeeds again. Local mail is watched either way.
    """

    def __init__(self, home: Path, sync=None) -> None:
        self.home = home
        self.sync = sync or sync_store
        self.failures = 0

    def pull(self) -> None:
        try:
            self.sync(home=self.home, pull_only=True)
        except Exception as exc:
            self.failures += 1
            if self.failures == SYNC_FAILURES_BEFORE_REPORT:
                print(
                    f"amail-monitor: sync failed {self.failures} times in a row"
                    f" (local mail still watched): {exc}",
                    file=sys.stderr, flush=True,
                )
            return
        self.failures = 0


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

    puller = Puller(store.home)
    pull = puller.pull

    last_sync = 0.0
    if args.sync_every > 0:
        pull()  # before resolving prefixes, so a thread that exists only remotely is found
        last_sync = time.monotonic()
    threads = resolve_threads(store, args.agent, args.thread) if args.thread else []

    notified_file = notified_path(store, args.agent, threads)
    seen = load_notified(notified_file)
    if seen is None:
        seen = {
            m["id"]
            for m in candidates(store, args.agent, threads, args.plan)
            if m["is_read"]
        }
        notified_file.parent.mkdir(parents=True, exist_ok=True)
        notified_file.touch()
        record_notified(notified_file, sorted(seen))

    while True:
        if args.sync_every > 0 and time.monotonic() - last_sync >= args.sync_every:
            last_sync = time.monotonic()
            pull()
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
        record_notified(notified_file, (m["id"] for m in batch))
        for msg in batch:
            print(format_event(msg), flush=True)
        if batch and args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
