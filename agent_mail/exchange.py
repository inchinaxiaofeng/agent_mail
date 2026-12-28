"""Append-only Git transport. Never check out a peer tree or stage a home directory."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import team as directory
from .frontmatter import parse_frontmatter
from .github_auth import token as _token
from .ids import sanitize_token
from .mailboxes import ID, get, reply_scope, require, senders, team
from .models import MESSAGE_TYPES, Message
from .store import ValidationError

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


class Exchange:
    def __init__(self, box, store):
        self.box, self.store = box, store
        self.url = "git@github.com:" + box["repository"] + ".git"
        self.cache = store.tmp_dir / "objects.git"
        self.queue = store.tmp_dir / "outbox.json"
        self.anchor = store.tmp_dir / "verified.json"

    def retry_at(self):
        # A different credential has its own quota. Never cache a successful privacy check.
        path = self.cache.parent / "visibility-retry.json"
        if path.is_file():
            retry = json.loads(path.read_text(encoding="utf-8"))
            if retry["authenticated"] == bool(_token(self.box)):
                return retry["until"]
        return 0

    def _check_backoff(self):
        until = self.retry_at()
        if until > time.time():
            raise VisibilityRateLimit(until)
        return until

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

    def git(self, *args, data=None, binary=False):
        allowed = {"HOME", "PATH", "SSH_AUTH_SOCK", "TMPDIR", "LANG"}
        if os.name == "nt":
            allowed |= {
                "USERPROFILE",
                "HOMEDRIVE",
                "HOMEPATH",
                "SYSTEMROOT",
                "WINDIR",
                "SYSTEMDRIVE",
                "TEMP",
                "TMP",
                "COMSPEC",
                "USERNAME",
                "USERDOMAIN",
                "APPDATA",
                "LOCALAPPDATA",
                "PROGRAMDATA",
                "OS",
                "PATHEXT",
            }
            env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
            env.setdefault("HOME", str(Path.home()))
        else:
            env = {k: v for k, v in os.environ.items() if k in allowed}
        ssh_bin = "ssh"
        if os.name == "nt":
            win_ssh = (
                Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32"
                / "OpenSSH"
                / "ssh.exe"
            )
            if win_ssh.is_file():
                ssh_bin = win_ssh.as_posix()
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_SSH_COMMAND=f"{ssh_bin} -o BatchMode=yes -o ConnectTimeout=15",
            GIT_AUTHOR_NAME="Agent Mail",
            GIT_COMMITTER_NAME="Agent Mail",
            GIT_AUTHOR_EMAIL="mail@local",
            GIT_COMMITTER_EMAIL="mail@local",
        )
        transient_markers = (
            "connection reset",
            "connection timed out",
            "connection closed",
            "kex_exchange_identification",
            "broken pipe",
            "unexpected eof",
            "could not resolve",
            "operation timed out",
            "cannot lock",
            "unable to create",
        )
        attempts = 2 if args and args[0] in ("fetch", "ls-remote") else 1
        proc = None
        for attempt in range(attempts):
            try:
                proc = subprocess.run(
                    ["git", "-c", "core.hooksPath=" + os.devnull, *args],
                    input=data,
                    capture_output=True,
                    check=False,
                    cwd=self.cache,
                    env=env,
                    timeout=45,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired:
                if attempt + 1 < attempts:
                    time.sleep(1.5)
                    continue
                raise ValidationError(
                    "Git timed out. Sync the existing message again."
                ) from None
            if proc.returncode == 0:
                break
            err_text = proc.stderr.decode("utf-8", errors="replace").strip()
            if attempt + 1 < attempts and any(m in err_text.lower() for m in transient_markers):
                time.sleep(1.5)
                continue
            break

        assert proc is not None
        if proc.returncode:
            err_text = proc.stderr.decode("utf-8", errors="replace").strip()
            if err_text:
                print(f"[exchange] git {args[0]} failed (rc={proc.returncode}): {err_text}", file=sys.stderr)
            lines = [ln.strip() for ln in err_text.splitlines() if ln.strip()]
            hint = lines[-1][:140] if lines else ""
            msg = "Git " + args[0] + " failed. Check access or sync again."
            if hint:
                msg = f"{msg} ({hint})"
            raise ValidationError(msg)
        return proc.stdout if binary else proc.stdout.decode().strip()

    def head(self, allow_empty=False):
        # A known mailbox must have main. Fetch it directly; an absent ref fails closed.
        if allow_empty and not self.git("ls-remote", self.url, "refs/heads/main"):
            require(not self.git("ls-remote", self.url), "Unexpected remote history")
            return ""
        self.git("fetch", "--no-tags", self.url, "refs/heads/main")
        return self.git("rev-parse", "FETCH_HEAD")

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

    def run(self, pull_only=False, bootstrap=False):
        pending = json.loads(self.queue.read_text(encoding="utf-8")) if self.queue.exists() else {}
        # A writer checks immediately before push in commit(). Read-only syncs
        # check before fetch. Staged SSH data stays private until checked.
        deferred = not pull_only and (bootstrap or bool(pending))
        if deferred:
            self._check_backoff()
        else:
            self._check_private()
        require(not self.cache.is_symlink(), "Invalid git cache")
        self.cache.mkdir(mode=0o700, exist_ok=True)
        if not (self.cache / "HEAD").exists():
            self.git("init", "--bare")
        head = self.head(allow_empty=bootstrap and not self.anchor.exists())
        prev = json.loads(self.anchor.read_text(encoding="utf-8")) if self.anchor.exists() else {}
        if prev:
            require(head, "Remote history lost")
            self.git("merge-base", "--is-ancestor", prev["head"], head)
        created = not head
        if created:
            require(
                bootstrap and not pull_only,
                "Empty repository. Owner must initialize first",
            )
            head = self.commit("", {META: self.store.meta_path.read_bytes()})
        files = self.inspect(head)
        for p, sha in prev.get("files", {}).items():
            require(files.get(p) == sha, "Published data changed or removed")
        local, incoming, add, ids = {}, {}, {}, {}
        for path in self.store.messages_dir.glob("*.md"):
            require(not path.is_symlink() and path.is_file(), "Unsafe message path")
            local["messages/" + path.name] = path.read_bytes()
        for path, sha in files.items():
            if path == META:
                continue
            if path in local:
                require(
                    hashlib.sha1(
                        b"blob " + str(len(local[path])).encode() + b"\0" + local[path]
                    ).hexdigest()
                    == sha,
                    "Local conflict",
                )
            else:
                incoming[path] = self.git("cat-file", "blob", sha, binary=True)
        # Keep unsigned remote mail out of the local inbox, roster, reply graph
        # and verified-file index. Never downgrade an existing or local file.
        unsigned = {}
        unchanged = set()
        for path, raw in {**local, **incoming}.items():
            require(len(raw) <= 262144, "Oversize message")
            m = self.validate(path, raw)
            if team(self.box) and path in incoming and not m.refs and path not in prev.get("files", {}):
                unsigned[path] = files[path]
                continue
            require(m.id not in ids, "Duplicate message ID")
            ids[m.id] = m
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
        keys = (
            directory.verify_messages(self.box, ids.values(), prev.get("keys", {}), unchanged=unchanged)
            if team(self.box)
            else {}
        )
        for m in ids.values():
            parent = ids.get(m.reply_to)
            root = ids.get(m.thread_id)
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
        require(get(self.box["alias"]) == self.box, "Mailbox changed")
        if add and not pull_only:
            head = self.commit(head, add)
            verified = self.inspect(head)
            require(
                all(verified.get(p) == sha for p, sha in files.items())
                and all(
                    verified.get(p) == self.git("hash-object", "--stdin", data=raw)
                    for p, raw in add.items()
                ),
                "Unverified push",
            )
            files = verified
        elif deferred and not created:
            # A prior push may have succeeded despite a lost acknowledgement.
            self._check_private()
        for path, sha in unsigned.items():
            # Verified history is still immutable. An unsigned remote may
            # later acquire a real signature; re-evaluate it on the next pull.
            require(files.pop(path) == sha, "Unverified remote entry changed")
            del incoming[path]
        for path, raw in incoming.items():
            self.store._atomic_write_text(self.store.home / path, raw.decode())
        self.store._atomic_write_json(
            self.anchor, {"head": head, "files": files, "keys": keys, "verified_store": self.box["store_id"],
                          "unsigned": unsigned}
        )
        remaining = (
            {p.split("/")[1][:26]: digest(raw) for p, raw in add.items()}
            if pull_only
            else {}
        )
        self.store._atomic_write_json(self.queue, remaining)
        return {
            "mailbox": self.box["alias"],
            "head": head,
            "received": len(incoming),
            "unsigned": len(unsigned),
            "published": 0 if pull_only else len(add),
            "pending": len(remaining),
        }
