"""Signed Issue pings on a dedicated branch. No checkout or mailbox writes."""

import base64
import hashlib
import json
import re
import tempfile
import time
from pathlib import Path

from . import mailboxes as mb
from . import team
from . import team_signing as signing
from .exchange import Exchange
from .issue_room import LINK
from .store import ValidationError
from .sync import _file_lock
from .team_delivery import VerifiedInbox
from .team_live import PRIVATE, RECEIPT, _normal

BRANCH = "refs/heads/amail-room-v1"
ACTION = ".github/workflows/amail-room.yml"
WORKFLOW = Path(__file__).with_name("room-action.yml").read_bytes()
READY = re.compile(r"ready/([1-9][0-9]{0,18})\.json")
TTL = 3600


def coordinates(box, url, comment=False):
    m = LINK.fullmatch(url)
    mb.require(
        m and m[1] == box["repository"] and bool(m[3]) == comment,
        "请使用该团队仓的原评论链接。"
        if comment
        else "请使用该团队仓的 Issue 主帖链接。",
    )
    values = int(m[2]), int(m[3] or 0)
    mb.require(max(values) < 2**63, "Invalid GitHub number")
    return values


def check_box(box):
    mb.require(
        mb.team(box)
        and box["enabled"]
        and not box.get("observe")
        and not box.get("mounting")
        and box["me"].startswith("human@"),
        "Requires a mounted team mailbox",
    )


def sender_key(box, sender, target):
    check_box(box)
    store = mb.open_box(box)
    inbox = VerifiedInbox(store)
    anchor = json.loads((store.tmp_dir / "verified.json").read_text(encoding="utf-8"))
    users, _ = team.directory(inbox._iter_messages())
    active = {
        a["name"] + "@" + user
        for user, profile in users.items()
        for a in profile["agents"]
        if a["enabled"]
    }
    mb.require(
        anchor.get("verified_store") == box["store_id"]
        and sender in active
        and target in active
        and sender.startswith("human@")
        and target.startswith("codex@"),
        "请先同步团队通讯录，核对发送人和 Codex 收件地址。",
    )
    return anchor["keys"][sender.split("@")[1]]


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("ascii")


def payload(r):
    return b"amail-room-v1\n" + encode({k: v for k, v in r.items() if k != "signature"})


def question(body, target):
    prefix = "/amail " + target + "\n"
    mb.require(
        isinstance(body, str)
        and body.startswith(prefix)
        and len(body) <= 1100
        and all(c.isprintable() or c == "\n" for c in body),
        "第一行须为 /amail codex@账号，第二行开始写简短问题。",
    )
    text = body[len(prefix) :].strip()
    mb.require(
        text and not PRIVATE.search(body) and not RECEIPT.fullmatch(_normal(text)),
        "请去除敏感内容或纯回执。",
    )
    return text


def signed(box, url, target, body):
    n, c = coordinates(box, url, True)
    question(body, target)
    sender = box["me"]
    trusted = sender_key(box, sender, target)
    key, pub = signing.account_key(sender.split("@")[1])
    mb.require(pub == trusted, "Team signing key mismatch")
    r = {
        "sender": sender,
        "target": target,
        "store": box["store_id"],
        "repository_id": str(box["repository_id"]),
        "issue": n,
        "comment": c,
        "sent": time.time(),
        "digest": hashlib.sha256(body.encode()).hexdigest(),
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "payload"
        path.write_bytes(payload(r))
        r["signature"] = signing.b64(
            signing.openssl("pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", path)
        )
    return r


def verify(box, event, cid):
    r, body = event["request"], event["body"]
    mb.require(
        set(r)
        == {
            "sender",
            "target",
            "store",
            "repository_id",
            "issue",
            "comment",
            "sent",
            "digest",
            "signature",
        }
        and r["store"] == box["store_id"]
        and r["repository_id"] == str(box["repository_id"])
        and type(r["issue"]) is int
        and r["issue"] > 0
        and type(r["comment"]) is int
        and r["comment"] == cid
        and type(r["sent"]) in (int, float)
        and 0 <= time.time() - r["sent"] <= TTL
        and team.address(r["sender"])
        and team.address(r["target"])
        and hashlib.sha256(body.encode()).hexdigest() == r["digest"],
        "Invalid room event",
    )
    text = question(body, r["target"])
    pub = sender_key(box, r["sender"], r["target"])
    with tempfile.TemporaryDirectory() as tmp:
        key, data, sig = (Path(tmp) / x for x in ("pub", "payload", "sig"))
        key.write_bytes(signing.SPKI + base64.b64decode(pub, validate=True))
        data.write_bytes(payload(r))
        sig.write_bytes(base64.b64decode(r["signature"], validate=True))
        signing.openssl(
            "pkeyutl",
            "-verify",
            "-rawin",
            "-pubin",
            "-keyform",
            "DER",
            "-inkey",
            key,
            "-in",
            data,
            "-sigfile",
            sig,
        )
    return text


class Feed(Exchange):
    def __init__(self, box):
        check_box(box)
        super().__init__(box, mb.open_box(box))
        self.cache = self.store.tmp_dir / "rooms.git"
        mb.require(not self.cache.is_symlink(), "Invalid room cache")
        self.cache.mkdir(mode=0o700, exist_ok=True)

    def lock(self):
        return _file_lock(self.cache.parent / "rooms.lock")

    def fetch(self):
        if not (self.cache / "HEAD").exists():
            self.git("init", "--bare")
        self.git("fetch", "--no-tags", self.url, BRANCH)
        return self.git("rev-parse", "FETCH_HEAD")

    def files(self, head):
        files = {}
        for line in self.git("ls-tree", "-rl", head).splitlines():
            attr, name = line.split("\t", 1)
            mode, kind, sha, size = attr.split()
            mb.require(
                mode == "100644"
                and kind == "blob"
                and int(size) <= 16384
                and (name in (ACTION, "request.json") or READY.fullmatch(name)),
                "Unexpected room branch content",
            )
            files[name] = sha
        mb.require(
            ACTION in files
            and self.git("cat-file", "blob", files[ACTION], binary=True) == WORKFLOW,
            "Room workflow mismatch. Check the installed version.",
        )
        return files

    def publish(self, request=None):
        with self.lock():
            if request is None:
                self.git("init", "--bare")
                mb.require(
                    not self.git("ls-remote", self.url, BRANCH), "Already installed"
                )
                base, path, raw = "", ACTION, WORKFLOW
            else:
                base = self.fetch()
                files = self.files(base)
                path, raw = "request.json", encode(request)
                cid = request["comment"]
                if f"ready/{cid}.json" in files or (
                    path in files
                    and json.loads(self.git("cat-file", "blob", files[path]))["comment"]
                    == cid
                ):
                    return {"state": "existing", "comment": cid}
            self.git("read-tree", *([base] if base else ["--empty"]))
            blob = self.git("hash-object", "-w", "--stdin", data=raw)
            self.git("update-index", "--add", "--cacheinfo", "100644", blob, path)
            new = self.git(
                "commit-tree",
                self.git("write-tree"),
                *(["-p", base] if base else []),
                "-m",
                "Request room verification"
                if base
                else "Install Agent Mail room verification",
            )
            self._check_private()
            mb.require(mb.get(self.box["alias"]) == self.box, "Mailbox changed")
            try:
                self.git(
                    "push",
                    "--force-with-lease=" + BRANCH + ":" + base,
                    self.url,
                    new + ":" + BRANCH,
                )
                self.git("merge-base", "--is-ancestor", new, self.fetch())
            except ValidationError:
                raise ValidationError(
                    f"请核对 {new} 和 Actions 状态，勿直接重发。"
                ) from None
            return {"state": "requested" if base else "installed", "commit": new}
