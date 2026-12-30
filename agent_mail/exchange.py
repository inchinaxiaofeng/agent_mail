"""Append-only mailbox sync engine and Git bare transport."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

from . import team as directory
from .frontmatter import parse_frontmatter
from .github_auth import token as _token
from .ids import sanitize_token
from .mailboxes import ID, get, reply_scope, require, senders, team
from .models import MESSAGE_TYPES, Message
from .store import ValidationError
from .transport import (
    SyncResult,
    content_digest,
    get_transport,
    transport_kind,
    verify_digest,
)

META = ".agent_mail.json"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class VisibilityRateLimit(ValidationError):
    def __init__(self, until):
        self.until = until
        when = time.strftime("%H:%M:%S", time.localtime(until))
        super().__init__(f"GitHub 检查次数已达上限，请在 {when} 后刷新，无需重发。")


def private(box, *, credential=None):
    # Query the same name used for SSH. Authenticated metadata also pins the numeric ID.
    token = _token(box) if credential is None else credential
    req = urllib.request.Request(
        "https://api.github.com/repos/" + box["repository"],
        headers={"Cache-Control": "no-cache", "User-Agent": "agent-mail"},
    )
    if token:
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.load(res)
            require(
                token
                and isinstance(data, dict)
                and data.get("visibility") == "private"
                and str(data.get("id")) == box["repository_id"]
                and data.get("full_name") == box["repository"]
                and data.get("default_branch") == "main",
                "Repository not private or binding changed",
            )
    except urllib.error.HTTPError as e:
        headers = e.headers or {}
        e.close()
        if e.code == 429 or (e.code == 403 and (
            headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After")
        )):
            now = int(time.time())
            reset = headers.get("X-RateLimit-Reset", "")
            delay = headers.get("Retry-After", "")
            until = now + int(delay) if delay.isdigit() else (
                int(reset) if reset.isdigit() else now + 60
            )
            raise VisibilityRateLimit(max(now + 15, min(until + 5, now + 3605))) from None
        if token or e.code != 404:
            raise ValidationError("GitHub visibility check failed") from None
    except (OSError, http.client.HTTPException):
        # Includes urllib URLError, TLS EOF and interrupted response bodies.
        # A failed check must never be interpreted as an anonymous 404.
        raise ValidationError(
            "暂时无法连接 GitHub 核对邮箱权限，请检查网络后刷新。待发邮件无需重发。"
        ) from None


class GitBareTransport:
    """Append-only Git bare repository transport. Never check out a peer tree."""

    digest_scheme = "git-sha1"

    def __init__(self, box, store):
        self.box, self.store = box, store
        self.url = "git@github.com:" + box.get("repository", "") + ".git"
        self.cache = store.tmp_dir / "objects.git"

    def retry_at(self):
        # A different credential has its own quota. Never cache a successful privacy check.
        from .platform_compat import read_json_safe
        path = self.cache.parent / "visibility-retry.json"
        if path.is_file():
            retry = read_json_safe(path, default=None)
            if isinstance(retry, dict) and retry.get("authenticated") == bool(_token(self.box)):
                try:
                    return float(retry.get("until", 0) or 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    def _check_backoff(self):
        until = self.retry_at()
        if until > time.time():
            raise VisibilityRateLimit(until)
        return until

    def check_backoff(self):
        return self._check_backoff()

    def _check_private(self):
        until = self._check_backoff()
        path = self.cache.parent / "visibility-retry.json"
        try:
            private(self.box)
        except VisibilityRateLimit as exc:
            self.store._atomic_write_json(
                path, {"authenticated": bool(_token(self.box)), "until": exc.until}
            )
            raise
        if until:
            path.unlink(missing_ok=True)

    def check_access(self):
        self._check_private()

    def prepare_local(self):
        require(not self.cache.is_symlink(), "Invalid git cache")
        self.cache.mkdir(mode=0o700, exist_ok=True)
        if not (self.cache / "HEAD").exists():
            self.git("init", "--bare")

    def git(self, *args, data=None, binary=False):
        env = {
            k: v
            for k, v in os.environ.items()
            if k in ("HOME", "PATH", "SSH_AUTH_SOCK", "TMPDIR", "LANG")
        }
        from .live_platform import runtime_env
        env.update(runtime_env())
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10",
            GIT_AUTHOR_NAME="Agent Mail",
            GIT_COMMITTER_NAME="Agent Mail",
            GIT_AUTHOR_EMAIL="mail@local",
            GIT_COMMITTER_EMAIL="mail@local",
        )
        try:
            proc = subprocess.run(
                ["git", "-c", "core.hooksPath=" + os.devnull, *args],
                input=data,
                capture_output=True,
                check=False,
                cwd=self.cache,
                env=env,
                timeout=35,
            )
        except subprocess.TimeoutExpired:
            raise ValidationError(
                "Git timed out. Sync the existing message again."
            ) from None
        require(
            not proc.returncode,
            "Git " + args[0] + " failed. Check access or sync again.",
        )
        return proc.stdout if binary else proc.stdout.decode().strip()

    def check_head(self):
        refs = self.git("ls-remote", self.url, "refs/heads/main").split()
        require(refs, "Missing main branch")
        return refs[0]

    def head(self, allow_empty=False):
        # A known mailbox must have main. Fetch it directly; an absent ref fails closed.
        if allow_empty and not self.git("ls-remote", self.url, "refs/heads/main"):
            require(not self.git("ls-remote", self.url), "Unexpected remote history")
            return ""
        self.git("fetch", "--no-tags", self.url, "refs/heads/main")
        return self.git("rev-parse", "FETCH_HEAD")

    def fetch_head(self, *, allow_empty=False):
        return self.head(allow_empty=allow_empty)

    def verify_ancestor(self, prev_head, current_head):
        self.git("merge-base", "--is-ancestor", prev_head, current_head)

    def inspect(self, head):
        files = {}
        if not head:
            return files
        for row in self.git("ls-tree", "-rl", head).splitlines():
            attrs, path = row.split("\t", 1)
            mode, kind, sha, size = attrs.split()
            # Repository housekeeping only. Never materialize it, treat it as
            # mail, or apply its patterns. read-tree preserves it on append.
            if path == ".gitignore" and mode == "100644" and kind == "blob" and int(size) <= 16384:
                continue
            require(
                mode == "100644"
                and kind == "blob"
                and int(size) <= 262144
                and (
                    path == META
                    or (
                        path.startswith("messages/")
                        and path.count("/") == 1
                        and path.endswith(".md")
                    )
                ),
                "Unsupported external file",
            )
            files[path] = sha
        require(META in files, "Missing mailbox manifest")
        meta = json.loads(self.git("cat-file", "blob", files[META]))
        require(
            meta.get("external") is True
            and meta.get("addressing")
            in (directory.MODES if team(self.box) else (None,))
            and meta.get("store_id") == self.box["store_id"]
            and meta.get("repository_id") == self.box["repository_id"],
            "Wrong remote mailbox",
        )
        return files

    def fetch_snapshot(self, head, *, prev_head="", prev_files=None):
        return head, self.inspect(head)

    def fetch_blob(self, path, expected_digest):
        return self.git("cat-file", "blob", expected_digest, binary=True)

    def cache_quarantined(self, path, expected_digest, raw):
        # Objects are already persisted in the local bare Git object store.
        return None

    def fetch_quarantined(self, path, expected_digest):
        require(not self.cache.is_symlink(), "Invalid git cache")
        return self.git("cat-file", "blob", expected_digest, binary=True)

    def commit(self, base, add):
        self.git("read-tree", *([base] if base else ["--empty"]))
        for path, raw in add.items():
            sha = self.git("hash-object", "-w", "--stdin", data=raw)
            self.git("update-index", "--add", "--cacheinfo", "100644", sha, path)
        tree = self.git("write-tree")
        new = self.git(
            "commit-tree", tree, *(["-p", base] if base else []), "-m", "Agent Mail"
        )
        require(get(self.box["alias"]) == self.box, "Mailbox disabled")
        self._check_private()
        if base:
            self.git("merge-base", "--is-ancestor", base, new)
        # Compare-and-swap, including a missing ref on bootstrap. Never replace a concurrent tip.
        self.git(
            "push",
            "--force-with-lease=refs/heads/main:" + base,
            self.url,
            new + ":refs/heads/main",
        )
        remote = self.head()
        self.git("merge-base", "--is-ancestor", new, remote)
        if remote != new:
            # A second writer appended between push and read-back. Verify our files
            # survived, but leave their tip for the next full import and validation.
            tip = self.inspect(remote)
            require(
                all(tip.get(p) == sha for p, sha in self.inspect(new).items()),
                "Published data changed during push",
            )
        return new

    def bootstrap(self, manifest_raw):
        return self.commit("", {META: manifest_raw})

    def append(self, base_head, files_to_add):
        new_head = self.commit(base_head, files_to_add)
        verified = self.inspect(new_head)
        added = {}
        for path, raw in files_to_add.items():
            expected = self.git("hash-object", "--stdin", data=raw)
            require(verified.get(path) == expected, "Unverified push")
            added[path] = expected
        return new_head, verified


_SYNC_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS msgs (
    msg_id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL,
    reply_to TEXT,
    from_agent TEXT NOT NULL,
    to_agent TEXT NOT NULL,
    refs_json TEXT NOT NULL
);
"""


class _SyncCache:
    """Local SQLite index of already-verified messages to avoid O(H) rescans."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns = []

    def _get_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        from .platform_compat import connect_sqlite
        conn = connect_sqlite(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SYNC_CACHE_SCHEMA)
        self._local.conn = conn
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            self._local.conn = None
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def __del__(self):
        self.close()

    def is_warm(self, store_id, head, file_count):
        if not self.db_path.is_file():
            return False
        try:
            conn = self._get_conn()
            rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            return (
                rows.get("store_id") == store_id
                and rows.get("head") == str(head)
                and rows.get("file_count") == str(file_count)
            )
        except sqlite3.Error:
            self.close()
            return False

    def load_team_state(self):
        try:
            row = self._get_conn().execute(
                "SELECT value FROM meta WHERE key = 'team_state'"
            ).fetchone()
            return json.loads(row["value"]) if row is not None else None
        except (sqlite3.Error, ValueError):
            return None

    def has_msg(self, msg_id):
        row = self._get_conn().execute(
            "SELECT 1 FROM msgs WHERE msg_id = ?", (msg_id,)
        ).fetchone()
        return row is not None

    def get_msg(self, msg_id):
        if not msg_id:
            return None
        row = self._get_conn().execute(
            "SELECT msg_id, thread_id, reply_to, from_agent, to_agent, refs_json "
            "FROM msgs WHERE msg_id = ?",
            (msg_id,),
        ).fetchone()
        if row is None:
            return None
        return SimpleNamespace(
            id=row["msg_id"],
            thread_id=row["thread_id"],
            reply_to=row["reply_to"],
            from_agent=row["from_agent"],
            to=[row["to_agent"]],
            refs=json.loads(row["refs_json"]),
        )

    def save_full(self, store_id, head, file_count, ids_by_id, path_by_id, team_state):
        try:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM msgs")
                rows = [
                    (
                        m.id,
                        path_by_id[m.id],
                        m.thread_id,
                        m.reply_to,
                        m.from_agent,
                        m.to[0],
                        json.dumps(m.refs, separators=(",", ":")),
                    )
                    for m in ids_by_id.values()
                    if m.id in path_by_id
                ]
                if rows:
                    conn.executemany(
                        "INSERT INTO msgs "
                        "(msg_id, path, thread_id, reply_to, from_agent, to_agent, refs_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                meta_rows = [
                    ("store_id", str(store_id)),
                    ("head", str(head)),
                    ("file_count", str(file_count)),
                    ("team_state", json.dumps(team_state or {}, separators=(",", ":"))),
                ]
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    meta_rows,
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.Error:
            self.close()

    def apply_delta(self, store_id, head, file_count, new_entries, team_state):
        try:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if new_entries:
                    conn.executemany(
                        "INSERT OR REPLACE INTO msgs "
                        "(msg_id, path, thread_id, reply_to, from_agent, to_agent, refs_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                m.id,
                                path,
                                m.thread_id,
                                m.reply_to,
                                m.from_agent,
                                m.to[0],
                                json.dumps(m.refs, separators=(",", ":")),
                            )
                            for path, m in new_entries
                        ],
                    )
                meta_rows = [
                    ("store_id", str(store_id)),
                    ("head", str(head)),
                    ("file_count", str(file_count)),
                ]
                if team_state is not None:
                    meta_rows.append(
                        ("team_state", json.dumps(team_state, separators=(",", ":")))
                    )
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    meta_rows,
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.Error:
            self.close()


class SyncEngine:
    """Transport-agnostic append-only synchronization, signature verification, and anchor manager."""

    def __init__(self, box, store, transport=None):
        self.box = box
        self.store = store
        self.queue = store.tmp_dir / "outbox.json"
        self.anchor = store.tmp_dir / "verified.json"
        self.transport = transport if transport is not None else get_transport(box, store)
        self._sync_cache = _SyncCache(store.tmp_dir / "sync-cache.sqlite3")

    def retry_at(self):
        return self.transport.retry_at()

    def _check_backoff(self):
        return self.transport.check_backoff()

    def check_head(self):
        return self.transport.check_head()

    def fetch_quarantined(self, path, expected_digest):
        return self.transport.fetch_quarantined(path, expected_digest)

    def validate(self, path, raw):
        meta, body = parse_frontmatter(raw.decode())
        m = Message.from_dict(meta, body)
        members = [self.box["me"], *self.box["peers"]]
        require(
            ID.fullmatch(m.id)
            and ID.fullmatch(m.thread_id)
            and m.type in MESSAGE_TYPES
            and path
            == f"messages/{m.id}_{sanitize_token(m.from_agent)}_{sanitize_token(m.type)}.md"
            and len(m.to) == 1
            and (
                (
                    directory.address(m.from_agent)
                    and (directory.address(m.to[0]) or directory.broadcast(m.to[0]))
                )
                if team(self.box)
                else (m.from_agent in members and m.to[0] in members)
            )
            and m.to[0] != m.from_agent
            and not (
                m.cc
                or m.plan_id
                or ((m.refs or m.target_session) and not team(self.box))
                or m.touched_files
                or m.branch
                or m.commit
            )
            and (not m.reply_to or ID.fullmatch(m.reply_to)),
            "Invalid external message",
        )
        return m

    def _check_generation(self, prev):
        current_gen = getattr(self.transport, "last_generation", "") or ""
        prev_gen = prev.get("store_generation", "") if prev else ""
        if prev_gen and current_gen:
            require(current_gen == prev_gen, "Remote store generation changed")
        return current_gen or prev_gen

    def _write_anchor(self, head, files, keys, unsigned, generation=""):
        payload = {
            "head": head,
            "files": files,
            "keys": keys,
            "verified_store": self.box["store_id"],
            "unsigned": unsigned,
        }
        if generation:
            payload["store_generation"] = generation
        self.store._atomic_write_json(self.anchor, payload)

    def _validate_thread_membership(self, m, lookup):
        parent = lookup(m.reply_to) if m.reply_to else None
        root = lookup(m.thread_id)
        require(root and not root.reply_to, "Invalid thread root")
        require(
            (not m.reply_to and m.thread_id == m.id)
            or (
                parent
                and parent.id != m.id
                and parent.thread_id == m.thread_id
                and reply_scope(
                    m.from_agent, m.to, parent.from_agent, parent.to, parent.refs
                )
            ),
            "Invalid thread",
        )

    def _try_fast_push(self, prev, pending):
        """Append-only fast push: publish pending outbox messages without pulling N peers."""
        if not (
            getattr(self.transport, "supports_fast_push", False)
            and prev
            and prev.get("verified_store") == self.box["store_id"]
            and not prev.get("unsigned")
        ):
            return None
        prev_files = prev.get("files", {})
        if not self._sync_cache.is_warm(
            self.box["store_id"], prev.get("head", ""), len(prev_files)
        ):
            return None

        add = {}
        new_msgs = {}
        new_entries = []
        for mid, expected_sha in pending.items():
            matches = list(self.store.messages_dir.glob(f"{mid}_*.md"))
            require(len(matches) == 1, "Missing outbox file")
            fpath = matches[0]
            require(not fpath.is_symlink() and fpath.is_file(), "Unsafe message path")
            raw = fpath.read_bytes()
            require(len(raw) <= 262144, "Oversize message")
            require(digest(raw) == expected_sha, "Unqueued or modified file")
            rel = "messages/" + fpath.name
            m = self.validate(rel, raw)
            require(
                m.id == mid and m.from_agent in senders(self.box),
                "Unqueued or modified file",
            )
            if rel in prev_files:
                require(verify_digest(raw, prev_files[rel]), "Local conflict")
                continue
            require(
                m.id not in new_msgs and not self._sync_cache.has_msg(m.id),
                "Duplicate message ID",
            )
            new_msgs[m.id] = m
            new_entries.append((rel, m))
            add[rel] = raw

        def _lookup(mid):
            if mid in new_msgs:
                return new_msgs[mid]
            return self._sync_cache.get_msg(mid)

        for m in new_msgs.values():
            if m.reply_to and (_lookup(m.reply_to) is None or _lookup(m.thread_id) is None):
                # Parent or thread root not yet in local cache; fall back to full sync.
                return None
            self._validate_thread_membership(m, _lookup)

        keys = prev.get("keys", {})
        new_team_state = None
        if team(self.box):
            team_state = self._sync_cache.load_team_state()
            if team_state is None:
                return None
            if new_msgs:
                keys, new_team_state = directory.verify_messages_with_state(
                    self.box, new_msgs.values(), keys, state=team_state
                )
            else:
                new_team_state = team_state

        require(get(self.box["alias"]) == self.box, "Mailbox changed")
        head = prev["head"]
        files = dict(prev_files)
        if add:
            head, appended = self.transport.append(head, add)
            gen = self._check_generation(prev)
            files.update(appended)
            require(
                all(
                    files.get(p) == content_digest(raw, scheme=self.transport.digest_scheme)
                    for p, raw in add.items()
                ),
                "Unverified push",
            )
        else:
            gen = self._check_generation(prev)

        self._sync_cache.apply_delta(
            self.box["store_id"], head, len(files), new_entries, new_team_state
        )
        self._write_anchor(head, files, keys, {}, generation=gen)
        self.store._atomic_write_json(self.queue, {})
        return SyncResult(
            mailbox=self.box["alias"],
            head=head,
            received=0,
            unsigned=0,
            published=len(add),
            pending=0,
        ).to_dict()

    def _try_incremental_pull(self, prev, head, pending):
        """O(delta) incremental pull using the warm local _SyncCache."""
        if not (
            getattr(self.transport, "supports_incremental", False)
            and prev
            and prev.get("verified_store") == self.box["store_id"]
            and not prev.get("unsigned")
        ):
            return None
        prev_files = prev.get("files", {})
        if not self._sync_cache.is_warm(
            self.box["store_id"], prev.get("head", ""), len(prev_files)
        ):
            return None

        gen = self._check_generation(prev)
        if head == prev.get("head"):
            return SyncResult(
                mailbox=self.box["alias"],
                head=head,
                received=0,
                unsigned=0,
                published=0,
                pending=len(pending),
            ).to_dict()

        head, files = self.transport.fetch_snapshot(
            head,
            prev_head=prev.get("head", ""),
            prev_files=prev_files,
        )
        gen = self._check_generation(prev)
        delta = getattr(self.transport, "last_delta_paths", None)
        if delta is None:
            return None

        incoming = {}
        unsigned = {}
        new_msgs = {}
        new_entries = []
        for path, sha in delta.items():
            if path == META:
                continue
            local_path = self.store.messages_dir / path.split("/", 1)[1]
            if local_path.exists():
                require(not local_path.is_symlink() and local_path.is_file(), "Unsafe message path")
                raw = local_path.read_bytes()
                require(verify_digest(raw, sha), "Local conflict")
                continue
            raw = self.transport.fetch_blob(path, sha)
            require(len(raw) <= 262144, "Oversize message")
            m = self.validate(path, raw)
            if team(self.box) and not m.refs and path not in prev_files:
                unsigned[path] = sha
                self.transport.cache_quarantined(path, sha, raw)
                continue
            require(
                m.id not in new_msgs and not self._sync_cache.has_msg(m.id),
                "Duplicate message ID",
            )
            incoming[path] = raw
            new_msgs[m.id] = m
            new_entries.append((path, m))

        keys = prev.get("keys", {})
        new_team_state = None
        if team(self.box):
            team_state = self._sync_cache.load_team_state()
            if team_state is None:
                return None
            if new_msgs:
                keys, new_team_state = directory.verify_messages_with_state(
                    self.box, new_msgs.values(), keys, state=team_state
                )
            else:
                new_team_state = team_state

        def _lookup(mid):
            if mid in new_msgs:
                return new_msgs[mid]
            return self._sync_cache.get_msg(mid)

        for m in new_msgs.values():
            self._validate_thread_membership(m, _lookup)

        require(get(self.box["alias"]) == self.box, "Mailbox changed")
        for path, sha in unsigned.items():
            require(files.pop(path) == sha, "Unverified remote entry changed")
        for path, raw in incoming.items():
            self.store._atomic_write_text(self.store.home / path, raw.decode())

        self._sync_cache.apply_delta(
            self.box["store_id"], head, len(files), new_entries, new_team_state
        )
        self._write_anchor(head, files, keys, unsigned, generation=gen)
        return SyncResult(
            mailbox=self.box["alias"],
            head=head,
            received=len(incoming),
            unsigned=len(unsigned),
            published=0,
            pending=len(pending),
        ).to_dict()

    def run(self, pull_only=False, bootstrap=False):
        from .platform_compat import read_json_strict
        pending = (
            read_json_strict(self.queue, error_cls=ValidationError, label="outbox.json")
            if self.queue.exists()
            else {}
        )
        # A writer checks immediately before push in commit(). Read-only syncs
        # check before fetch. Staged SSH data stays private until checked.
        deferred = not pull_only and (bootstrap or bool(pending))
        if deferred:
            self.transport.check_backoff()
        else:
            self.transport.check_access()
        self.transport.prepare_local()
        prev = (
            read_json_strict(self.anchor, error_cls=ValidationError, label="verified.json")
            if self.anchor.exists()
            else {}
        )

        # Fast append-only push path: publish pending outbox messages directly
        # without downloading all other writers' messages first.
        if not pull_only and not bootstrap and pending:
            fast_res = self._try_fast_push(prev, pending)
            if fast_res is not None:
                return fast_res

        head = self.transport.fetch_head(allow_empty=bootstrap and not self.anchor.exists())
        if prev:
            require(head, "Remote history lost")
            self._check_generation(prev)
            self.transport.verify_ancestor(prev["head"], head)
        created = not head
        if created:
            require(
                bootstrap and not pull_only,
                "Empty repository. Owner must initialize first",
            )
            head = self.transport.bootstrap(self.store.meta_path.read_bytes())

        # Incremental pull path: verify only newly arrived delta blobs using _SyncCache.
        if (pull_only or not pending) and not created:
            inc_res = self._try_incremental_pull(prev, head, pending)
            if inc_res is not None:
                return inc_res

        head, files = self.transport.fetch_snapshot(
            head,
            prev_head=prev.get("head", ""),
            prev_files=prev.get("files") if prev else None,
        )
        gen = self._check_generation(prev)
        for p, sha in prev.get("files", {}).items():
            require(files.get(p) == sha, "Published data changed or removed")
        local, incoming, add, ids, path_by_id = {}, {}, {}, {}, {}
        for path in self.store.messages_dir.glob("*.md"):
            require(not path.is_symlink() and path.is_file(), "Unsafe message path")
            local["messages/" + path.name] = path.read_bytes()
        for path, sha in files.items():
            if path == META:
                continue
            if path in local:
                require(verify_digest(local[path], sha), "Local conflict")
            else:
                incoming[path] = self.transport.fetch_blob(path, sha)
        # Keep unsigned remote mail out of the local inbox, roster, reply graph
        # and verified-file index. Never downgrade an existing or local file.
        unsigned = {}
        unchanged = set()
        for path, raw in {**local, **incoming}.items():
            require(len(raw) <= 262144, "Oversize message")
            m = self.validate(path, raw)
            if team(self.box) and path in incoming and not m.refs and path not in prev.get("files", {}):
                unsigned[path] = files[path]
                self.transport.cache_quarantined(path, files[path], raw)
                continue
            require(m.id not in ids, "Duplicate message ID")
            ids[m.id] = m
            path_by_id[m.id] = path
            if (prev.get("verified_store") == self.box["store_id"] and path in local
                    and path in files and prev.get("files", {}).get(path) == files[path]):
                unchanged.add(m.id)
            if path not in files:
                require(
                    pending.get(m.id) == digest(raw)
                    and m.from_agent in senders(self.box),
                    "Unqueued or modified file",
                )
                add[path] = raw
        require(set(pending) <= set(ids), "Missing outbox file")
        full_team_state = {}
        if team(self.box):
            keys, full_team_state = directory.verify_messages_with_state(
                self.box, ids.values(), prev.get("keys", {}), unchanged=unchanged
            )
        else:
            keys = {}
        for m in ids.values():
            self._validate_thread_membership(m, ids.get)
        require(get(self.box["alias"]) == self.box, "Mailbox changed")
        if add and not pull_only:
            head, appended = self.transport.append(head, add)
            gen = self._check_generation(prev)
            merged = dict(files)
            merged.update(appended)
            require(
                all(merged.get(p) == sha for p, sha in files.items())
                and all(
                    merged.get(p) == content_digest(raw, scheme=self.transport.digest_scheme)
                    for p, raw in add.items()
                ),
                "Unverified push",
            )
            files = merged
        elif deferred and not created:
            # A prior push may have succeeded despite a lost acknowledgement.
            self.transport.check_access()
        for path, sha in unsigned.items():
            # Verified history is still immutable. An unsigned remote may
            # later acquire a real signature; re-evaluate it on the next pull.
            require(files.pop(path) == sha, "Unverified remote entry changed")
            del incoming[path]
        for path, raw in incoming.items():
            self.store._atomic_write_text(self.store.home / path, raw.decode())
        if getattr(self.transport, "supports_incremental", False):
            self._sync_cache.save_full(
                self.box["store_id"], head, len(files), ids, path_by_id, full_team_state
            )
        self._write_anchor(head, files, keys, unsigned, generation=gen)
        remaining = (
            {p.split("/")[1][:26]: digest(raw) for p, raw in add.items()}
            if pull_only
            else {}
        )
        self.store._atomic_write_json(self.queue, remaining)
        return SyncResult(
            mailbox=self.box["alias"],
            head=head,
            received=len(incoming),
            unsigned=len(unsigned),
            published=0 if pull_only else len(add),
            pending=len(remaining),
        ).to_dict()


class Exchange(GitBareTransport):
    """Backwards-compatible facade over SyncEngine + GitBareTransport / HttpSqliteTransport."""

    def __init__(self, box, store):
        super().__init__(box, store)
        self.queue = store.tmp_dir / "outbox.json"
        self.anchor = store.tmp_dir / "verified.json"
        self._transport = (
            get_transport(box, store) if transport_kind(box) != "git-bare" else self
        )
        self._engine = SyncEngine(box, store, transport=self._transport)

    def retry_at(self):
        if self._transport is not self:
            return self._transport.retry_at()
        return super().retry_at()

    def _check_backoff(self):
        if self._transport is not self:
            return self._transport.check_backoff()
        return super()._check_backoff()

    def check_head(self):
        if self._transport is not self:
            return self._transport.check_head()
        return super().check_head()

    def fetch_quarantined(self, path, expected_digest):
        if self._transport is not self:
            return self._transport.fetch_quarantined(path, expected_digest)
        return super().fetch_quarantined(path, expected_digest)

    def validate(self, path, raw):
        return self._engine.validate(path, raw)

    def run(self, pull_only=False, bootstrap=False):
        return self._engine.run(pull_only=pull_only, bootstrap=bootstrap)
