"""Opt-in outbound sync for a dedicated Codex/agy/cc mailbox on origin/main."""
from pathlib import Path
import os
import re
import sys
import time

from .ids import sanitize_token
from .store import MailStore
from .sync import GitIndexLocked, SyncError, _run_git, _sync_lock, _sync_store_locked

REF = "refs/remotes/origin/main"
NAME = re.compile(r"([0-9A-Z]{26})_(codex|agy|cc)_([a-z0-9_.-]+)\.md")
PROTOCOL = re.compile(
    r"messages/[0-9A-Z]{26}_[\w.-]+\.md|(?:registry|cursors|claims)/[\w.-]+__[\w.-]+\.json"
    r"|plans/[\w.-]+/(?:plan\.md|updates/[0-9A-Z]{26}_[\w.-]+\.md)"
)


def git(home, *args):
    return _run_git(home, list(args)).stdout.strip()


def verify_target(home, dest):
    if not dest or not (home / ".git").is_dir() or git(home, "symbolic-ref", "--short", "HEAD") != "main":
        raise ValueError("unexpected repository or branch")
    for flags in ([], ["--push"]):
        if git(home, "remote", "get-url", *flags, "--all", "origin") != dest:
            raise ValueError("unexpected destination")


def _published(home):
    tree = git(home, "ls-tree", "-r", REF, "--", "messages")
    return {row.split("\t", 1)[1]: row.split()[2] for row in tree.splitlines()}


def _hashes(home, paths):
    # Bound the argument list when checking a large mailbox after a restart.
    hashes = []
    for start in range(0, len(paths), 256):
        batch = paths[start:start + 256]
        hashes.extend(git(home, "hash-object", "--", *batch).splitlines())
    if len(hashes) != len(paths):
        raise SyncError("incomplete message hash list")
    return hashes


def pending(store):
    # The existing watcher may already have committed the mail in pull-only mode.
    # Comparing against HEAD or looking only at untracked files would miss it.
    published = _published(store.home)
    matches = []
    result = set()
    for path in store.messages_dir.glob("*.md"):
        match = NAME.fullmatch(path.name)
        rel = "messages/" + path.name
        if not match or path.is_symlink() or not path.is_file():
            continue
        if rel in published:
            matches.append(rel)
            continue
        message = store._load_message_file(path)
        # MailStore writes review.request as review-request. Accept older dotted names too.
        mid, sender, kind = match.groups()
        if ((message.id, message.from_agent, message.node) == (mid, sender, store.node)
                and kind in (sanitize_token(message.type), message.type)):
            result.add(rel)
    # A push may have succeeded before the connection failed. A matching ID
    # only proves delivery if the original contents also match.
    for rel, sha in zip(matches, _hashes(store.home, matches)):
        if sha != published[rel]:
            raise SyncError(f"remote message differs: {Path(rel).name[:26]}")
    return result


def sync_once(home: Path, dest: str) -> int:
    """Sync local outgoing messages only to the independently configured destination."""
    with _sync_lock(home):
        verify_target(home, dest)
        store = MailStore(home)
        if not pending(store):
            return 0
        if (home / ".git" / "index.lock").exists():
            raise GitIndexLocked("Git index locked")
        git(home, "fetch", "origin", "main")
        batch = pending(store)
        if not batch:
            return 0
        # Native Agent Mail sync commits the whole store. Refuse unknown paths
        # (including files removed in later local commits) before running it.
        changed = git(home, "log", "--format=", "--name-only", "--no-renames", REF + "..HEAD").splitlines()
        changed += git(home, "diff", "--name-only", "--no-renames", "HEAD").splitlines()
        changed += git(home, "ls-files", "--others", "--exclude-standard").splitlines()
        if any(p and (not PROTOCOL.fullmatch(p) or (home / p).is_symlink()) for p in changed):
            raise ValueError("unexpected files in outgoing changes")
        paths = sorted(batch)
        expected = _hashes(home, paths)
        result = _sync_store_locked(home, "origin", "main", None, False, store.node)
        # A missing or changed file must not be mistaken for a confirmed push.
        blobs = _published(home)
        if not result["pushed"] or expected != [blobs.get(p) for p in paths]:
            raise SyncError("push not confirmed")
        return len(batch)


def run(home: Path, dest: str) -> int:
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    ssh_bin = "ssh" if sys.platform == "win32" else "/usr/bin/ssh"
    os.environ["GIT_SSH_COMMAND"] = f"{ssh_bin} -o BatchMode=yes -o ConnectTimeout=10"
    try:
        while True:
            n = sync_once(home, dest)
            if not n:
                return 0
            print(time.strftime("%F %T"), "synced", n, "outgoing messages", flush=True)
    except Exception as exc:
        # Never put message bodies, credentials or Git diagnostics in the log.
        print(time.strftime("%F %T"), "outgoing sync deferred:", type(exc).__name__, file=sys.stderr)
        return 1
