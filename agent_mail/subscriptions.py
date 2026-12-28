"""One pending revision per explicitly selected Board entry. No independent wake path."""

from __future__ import annotations

import re
import time
import uuid
from collections import defaultdict

from . import board, hub
from .store import ValidationError

SCHEMA = """CREATE TABLE IF NOT EXISTS watches(
 wid INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, agent TEXT NOT NULL, scope TEXT NOT NULL,
 num INTEGER NOT NULL, topic TEXT NOT NULL, author TEXT NOT NULL, login TEXT NOT NULL, label TEXT NOT NULL,
 rev INTEGER NOT NULL, action TEXT NOT NULL, summary TEXT, pending REAL, offered REAL,
 due REAL DEFAULT 0, failures INTEGER DEFAULT 0, lease TEXT, checked REAL, stamp TEXT,
 UNIQUE(repo,agent,scope,num,author,label))"""
INTERVAL = 180


def split(repo):
    return (repo[7:], "issues") if repo.startswith("issues:") else (repo, "discussions")


def listing(db, repo, agent, target):
    return [
        dict(r)
        for r in db.execute(
            "SELECT num,login AS author,label AS key,rev,action,CASE WHEN failures=0 THEN summary END AS summary,pending,offered,failures,checked,due "
            "FROM watches WHERE repo=? AND agent=? AND scope=? ORDER BY num,login,label",
            (repo, agent, target),
        )
    ]


def change(database, repo, agent, target, number, by, key, enable, *, expected=None):
    hub.require(
        type(number) is int
        and 0 < number < 2**31
        and re.fullmatch(board.KEY, key)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", by),
        "请核对编号、作者和结论标识",
    )
    by = by.lower()
    selector = (repo, agent, target, number, by, key)
    where = "repo=? AND agent=? AND scope=? AND num=? AND login=? AND label=?"
    with database() as db:
        if not enable:
            removed = db.execute("DELETE FROM watches WHERE " + where, selector).rowcount
            return {"subscribed": False, "removed": removed}
        existing = db.execute("SELECT rev FROM watches WHERE " + where, selector).fetchone()
        if existing:
            return {"subscribed": True, "existing": True, "rev": existing[0]}
    name, source = split(repo)
    topic, heads, _ = board.snapshot(name, number, source)
    matches = [
        (uid, e)
        for (uid, k), e in heads.items()
        if k == key and e["by"].lower() == by and e["state"] == "current"
    ]
    hub.require(len(matches) == 1 and topic["id"], "请先核对当前有效结论、作者和原帖。")
    uid, event = matches[0]
    hub.require(
        expected is None or (type(expected) is int and expected == event["rev"]),
        "结论已有新版本，请重新查看后再订阅。",
    )
    now = time.time()
    with database() as db:
        # A random login change cannot move the subscription to a different node.
        existing = db.execute("SELECT rev,author FROM watches WHERE " + where, selector).fetchone()
        if existing:
            hub.require(existing["author"] == uid, "作者已变化，请检查订阅。")
            return {"subscribed": True, "existing": True, "rev": existing["rev"]}
        db.execute(
            "INSERT OR IGNORE INTO watches(repo,agent,scope,num,login,label,topic,author,rev,action,due,checked,stamp) "
            "VALUES(?,?,?,?,?,?,?,?,?,'put',?,?,?)",
            (*selector, topic["id"], uid, event["rev"], now + INTERVAL, now, topic["stamp"]),
        )
        row = db.execute("SELECT rev FROM watches WHERE " + where, selector).fetchone()
        hub.require(row, "此账号曾更名，请核对已有订阅。")
    return {"subscribed": True, "rev": row[0], "historical": 0}


def _save(db, watch, token, topic, heads, trail, now):
    wid = watch["wid"]
    item = heads.get((watch["author"], watch["label"]))
    valid = (
        topic["id"] == watch["topic"]
        and item
        and item["state"] in ("current", "withdrawn")
        and (
            item["rev"] == watch["rev"]
            or (
                item["rev"] > watch["rev"]
                and any(e["rev"] == watch["rev"] and e["state"] == "superseded" for e in trail)
            )
        )
    )
    if not valid:
        # Missing, edited or regressed evidence cannot be treated as a new revision.
        db.execute(
            "UPDATE watches SET lease=NULL,due=?,failures=failures+1,stamp=NULL "
            "WHERE wid=? AND lease=?",
            (now + min(3600, INTERVAL * 2 ** min(5, watch["failures"] + 1)), wid, token),
        )
        return 0
    db.execute(
        "UPDATE watches SET checked=?,lease=NULL,due=?,failures=0,stamp=? WHERE wid=? AND lease=?",
        (now, now + INTERVAL, topic["stamp"], wid, token),
    )
    if item["rev"] == watch["rev"]:
        return 0
    summary = hub._text(item["text"], 90)
    return db.execute(
        "UPDATE watches SET rev=?,action=?,summary=?,pending=coalesce(pending,?),offered=NULL "
        "WHERE wid=? AND rev=?",
        (item["rev"], item["action"], summary, now, wid, watch["rev"]),
    ).rowcount


def refresh(repo, database, manual):
    now = time.time()
    token = uuid.uuid4().hex
    groups = defaultdict(list)
    with database() as db:
        rows = db.execute(
            "SELECT * FROM watches WHERE repo IN (?,?) ORDER BY due,wid", (repo, "issues:" + repo)
        ).fetchall()
        if not rows:
            return None
        for row in rows:
            if row["due"] > now and (not manual or row["lease"] or row["failures"]):
                continue
            key = row["repo"], row["num"]
            if len(groups) >= 4 and key not in groups:
                continue
            groups[key].append(row)
            db.execute(
                "UPDATE watches SET lease=?,due=? WHERE wid=?", (token, now + 120, row["wid"])
            )
    changed = 0
    for (scope, num), entries in groups.items():
        name, source = split(scope)
        try:
            stamps = {w["stamp"] for w in entries}
            cached = stamps.pop() if not manual and len(stamps) == 1 else None
            result = board.snapshot(name, num, source, unchanged=cached)
        except (ValidationError, OSError):
            # Keep any known pending revision until a successful refresh, but never
            # present it as current during a failed refresh.
            with database() as db:
                for w in entries:
                    delay = min(3600, INTERVAL * 2 ** min(5, w["failures"] + 1))
                    db.execute(
                        "UPDATE watches SET lease=NULL,failures=failures+1,due=? WHERE wid=? AND lease=?",
                        (now + delay, w["wid"], token),
                    )
            continue
        with database() as db:
            for w in entries:
                if db.execute(
                    "SELECT 1 FROM watches WHERE wid=? AND lease=?", (w["wid"], token)
                ).fetchone():
                    if result is None:
                        db.execute(
                            "UPDATE watches SET lease=NULL,due=?,failures=0,checked=? WHERE wid=?",
                            (now + INTERVAL, now, w["wid"]),
                        )
                    else:
                        changed += _save(db, w, token, *result, now)
    with database() as db:
        failures = db.execute(
            "SELECT count(*) FROM watches WHERE repo IN (?,?) AND failures>0",
            (repo, "issues:" + repo),
        ).fetchone()[0]
    return {"changed": changed, "checked": len(groups), "failed": failures}


def pending(db, loc):
    return db.execute(
        "SELECT * FROM watches WHERE agent=? AND scope=? AND pending IS NOT NULL "
        "AND failures=0 AND lease IS NULL ORDER BY pending,wid",
        loc,
    ).fetchall()


def offer(db, row):
    db.execute("UPDATE watches SET offered=?,pending=NULL WHERE wid=?", (time.time(), row["wid"]))
    return [
        *split(row["repo"]),
        row["num"],
        row["login"],
        row["label"],
        row["rev"],
        "撤回" if row["action"] == "withdraw" else "更新",
        row["summary"],
    ]
