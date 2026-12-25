"""Local subscriptions for signed Issue pings. Never sends replies or changes mail."""

import json
import time
from contextlib import contextmanager

from . import mailboxes as mb
from . import team, team_live
from .issue_room import LINK
from .room_git import READY, TTL, Feed, check_box, coordinates, signed, verify
from .store import ValidationError
from .team_delivery import _database, _scope


@contextmanager
def dbopen():
    with _database() as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS room_head(store TEXT PRIMARY KEY, sha TEXT);
        CREATE TABLE IF NOT EXISTS room_sub(
          store TEXT, issue INTEGER, target TEXT, since REAL, session TEXT, peer TEXT,
          PRIMARY KEY(store,issue,target));
        CREATE TABLE IF NOT EXISTS room_in(
          store TEXT, comment INTEGER, target TEXT, issue INTEGER, sender TEXT, session TEXT,
          started REAL, state TEXT, question TEXT, answer TEXT, usage TEXT,
          PRIMARY KEY(store,comment));
        """)
        yield db


def target_for(box):
    check_box(box)
    target = "codex@" + box["me"].split("@")[1]
    _scope(box, target)
    return target


def receiver(db, box, target, session, peer):
    row = db.execute(
        "SELECT config,expires FROM receivers WHERE store=? AND identity=? AND session=?",
        (box["store_id"], target, session),
    ).fetchone()
    mb.require(
        row and (not row["expires"] or row["expires"] > time.time()),
        "Live 接收端未注册或已失效",
    )
    cfg = json.loads(row["config"])
    peers = cfg.get("live_peer") or []
    mb.require(
        cfg["adapter"] == "codex-live"
        and cfg.get("live_enabled", True) is True
        and (peer in peers or "*" in peers)
        and not any(cfg.get(k) for k in ("thread", "repo", "message", "new"))
        and team.address(peer)
        and peer.startswith("human@"),
        "请核对 Live 接收身份和发送人授权",
    )
    return cfg


def subscription(box, url, action="signals", session="", peer=""):
    target = target_for(box)
    n, _ = coordinates(box, url)
    key = (box["store_id"], n, target)
    with dbopen() as db:
        db.execute("BEGIN IMMEDIATE")
        if action == "subscribe":
            if session:
                receiver(db, box, target, session, peer)
            mb.require(bool(session) == bool(peer), "唤醒需同时指定 --wake 和 --allow")
            db.execute(
                """INSERT INTO room_sub VALUES(?,?,?,?,?,?)
                ON CONFLICT(store,issue,target) DO UPDATE SET since=excluded.since,
                session=excluded.session,peer=excluded.peer
                WHERE session!=excluded.session OR peer!=excluded.peer""",
                (*key, time.time(), session, peer),
            )
        elif action == "unsubscribe":
            db.execute(
                "DELETE FROM room_sub WHERE store=? AND issue=? AND target=?", key
            )
        sub = db.execute(
            "SELECT * FROM room_sub WHERE store=? AND issue=? AND target=?", key
        ).fetchone()
        rows = db.execute(
            """SELECT comment,sender,state,question,answer,session FROM room_in
                        WHERE store=? AND issue=? AND target=? ORDER BY started DESC LIMIT 10""",
            key,
        )
        return {
            "target": target,
            "mode": ("wake" if sub["session"] else "silent") if sub else "off",
            "session": sub["session"] if sub else "",
            "peer": sub["peer"] if sub else "",
            "signals": [
                dict(row, url=url + "#issuecomment-" + str(row["comment"]))
                for row in rows
            ],
        }


def consume(box, event, cid):
    r = event["request"]
    target = target_for(box)
    if r["target"] != target:
        return "other"
    store, n, now = box["store_id"], r["issue"], time.time()
    if type(n) is not int or not 0 < n < 2**63 or not 0 < cid < 2**63:
        return "invalid"
    key = (store, n, target)
    with dbopen() as db:
        sub = db.execute(
            "SELECT * FROM room_sub WHERE store=? AND issue=? AND target=?", key
        ).fetchone()
        if (
            not sub
            or type(r["sent"]) not in (int, float)
            or r["sent"] < sub["since"]
            or now - r["sent"] > TTL
        ):
            return "inactive"
        if db.execute(
            "SELECT 1 FROM room_in WHERE store=? AND comment=?", (store, cid)
        ).fetchone():
            return "duplicate"
        text = verify(box, event, cid)
        db.execute("BEGIN IMMEDIATE")
        if (
            sub
            != db.execute(
                "SELECT * FROM room_sub WHERE store=? AND issue=? AND target=?", key
            ).fetchone()
        ):
            return "inactive"
        session = sub["session"]
        state = "silent"
        if session and sub["peer"] == r["sender"]:
            try:
                cfg = receiver(db, box, target, session, r["sender"])
                mb.require(cfg.get("since", 0) <= r["sent"], "Live profile changed")
                recent = db.execute(
                    """SELECT COUNT(*) FROM room_in
                    WHERE store=? AND target=? AND started>? AND state NOT IN ('silent','limited')""",
                    (store, target, now - 600),
                ).fetchone()[0]
                state = "limited" if recent >= 3 else "reserved"
            except ValidationError:
                state = "silent"
        inserted = db.execute(
            "INSERT OR IGNORE INTO room_in VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (store, cid, target, n, r["sender"], session, now, state, text, "", "{}"),
        )
        if not inserted.rowcount:
            return "duplicate"
    if state != "reserved":
        return state
    # A crash after reservation is ambiguous. Never re-run the model automatically.
    state, draft, usage = "review", "", {}
    try:
        with dbopen() as db:
            if (
                sub
                == db.execute(
                    "SELECT * FROM room_sub WHERE store=? AND issue=? AND target=?", key
                ).fetchone()
                and receiver(db, box, target, session, r["sender"]) == cfg
                and mb.get(box["alias"]) == box
            ):
                answer = team_live._model(
                    cfg["live_model"],
                    [{"speaker": "peer", "subject": "", "body": text}],
                )
                usage = getattr(answer, "usage", {})
                if not answer or team_live.RECEIPT.fullmatch(team_live._normal(answer)):
                    state = "quiet"
                elif (
                    len(answer) <= 8000
                    and not team_live.PRIVATE.search(answer)
                    and not team_live.URL.search(answer)
                    and all(c.isprintable() or c in "\n\t" for c in answer)
                ):
                    state, draft = "draft", str(answer)
    finally:
        with dbopen() as db:
            db.execute(
                "UPDATE room_in SET state=?,answer=?,usage=? WHERE store=? AND comment=?",
                (state, draft, json.dumps(usage), store, cid),
            )
    return state


def scan(box):
    feed = Feed(box)
    counts = {}
    with feed.lock():
        head = feed.fetch()
        with dbopen() as db:
            previous = db.execute(
                "SELECT sha FROM room_head WHERE store=?", (box["store_id"],)
            ).fetchone()
            if previous and previous["sha"] == head:
                return {"head": head, "results": {}}
            files = feed.files(head)
            known = {
                row[0]
                for row in db.execute(
                    "SELECT comment FROM room_in WHERE store=?", (box["store_id"],)
                )
            }
        for name, sha in files.items():
            m = READY.fullmatch(name)
            if not m or int(m[1]) in known:
                continue
            try:
                value = json.loads(feed.git("cat-file", "blob", sha))
                result = consume(box, value, int(m[1]))
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                ValidationError,
                RecursionError,
            ):
                result = "invalid"
            counts[result] = counts.get(result, 0) + 1
        if not counts.get("invalid"):
            with dbopen() as db:
                db.execute(
                    "INSERT OR REPLACE INTO room_head VALUES(?,?)",
                    (box["store_id"], head),
                )
    return {"head": head, "results": counts}


def active(box):
    if not (mb.config().parent / "receivers.sqlite3").is_file():
        return False
    with dbopen() as db:
        return bool(
            db.execute(
                "SELECT 1 FROM room_sub WHERE store=?", (box["store_id"],)
            ).fetchone()
        )


def dispatch(args):
    import sys

    box = mb.get(args.mailbox)
    check_box(box)
    if args.wake or args.allow:
        mb.require(
            args.action == "subscribe" and args.wake and args.allow,
            "Use --subscribe --wake SESSION --allow human@LOGIN",
        )
    if args.action == "list":
        mb.require(not args.url, "Use --list without a URL")
        return {"rooms": [r for r in subscriptions() if r["alias"] == box["alias"]]}
    if args.action == "install":
        mb.require(not args.url, "Install once per team without a URL")
        return Feed(box).publish()
    if args.action == "check":
        mb.require(
            not args.url and active(box), "Use --check without a URL after subscribing"
        )
        return scan(box)
    mb.require(args.url, "Specify a GitHub Issue URL")
    if args.ping:
        mb.require(not sys.stdin.isatty(), "Pipe the exact /amail comment from stdin")
        body = sys.stdin.read(4097)
        mb.require(len(body) <= 4096, "Comment too long")
        return Feed(box).publish(
            signed(box, args.url, args.ping, body.replace("\r\n", "\n").strip())
        )
    mb.require(args.action, "Choose --subscribe, --unsubscribe or --signals")
    return subscription(box, args.url, args.action, args.wake, args.allow)


def subscriptions():
    if not (mb.config().parent / "receivers.sqlite3").is_file():
        return []
    boxes = {
        b["store_id"]: b
        for b in mb.entries().values()
        if b["enabled"]
        and mb.team(b)
        and not b.get("observe")
        and not b.get("mounting")
    }
    items = []
    with dbopen() as db:
        for row in db.execute("""SELECT s.*, MAX(i.started) AS latest FROM room_sub s
                LEFT JOIN room_in i USING(store,issue,target)
                GROUP BY s.store,s.issue,s.target ORDER BY latest DESC,s.since DESC"""):
            b = boxes.get(row["store"])
            if b and row["target"] in mb.senders(b):
                items.append(
                    {
                        "alias": b["alias"],
                        "issue": row["issue"],
                        "url": "https://github.com/"
                        + b["repository"]
                        + "/issues/"
                        + str(row["issue"]),
                        "mode": "wake" if row["session"] else "silent",
                    }
                )
    return items


def local(url, op):
    """Web can opt into silent receipt but never authorize models or send a ping."""
    if op == "list" and url == "":
        return {"rooms": subscriptions()}
    mb.require(
        op in ("signals", "subscribe", "unsubscribe")
        and isinstance(url, str)
        and len(url) <= 512,
        "Unknown subscription operation",
    )
    match = LINK.fullmatch(url)
    if match:
        for box in mb.entries().values():
            if (
                box["enabled"]
                and box.get("repository") == match[1]
                and mb.team(box)
                and not box.get("observe")
            ):
                return subscription(box, url.split("#")[0], op)
    return {"mode": "unavailable"}


class Scheduler:
    """One future per active mailbox. No timer, worker or network for unselected stores."""

    def __init__(self):
        self.next = {}
        self.jobs = {}
        self.delay = {}

    def tick(self, box, pool):
        alias = box["alias"]
        job = self.jobs.get(alias)
        if job:
            if not job.done():
                return
            del self.jobs[alias]
            if job.exception():
                delay = self.delay[alias] = min(1800, 2 * self.delay.get(alias, 90))
                self.next[alias] = time.monotonic() + delay
                return {
                    "mailbox": alias,
                    "room_error": type(job.exception()).__name__,
                    "retry_in": delay,
                }
            self.delay.pop(alias, None)
        if time.monotonic() >= self.next.get(alias, 0):
            self.next[alias] = time.monotonic() + 180
            if active(box):
                self.jobs[alias] = pool.submit(scan, box)
