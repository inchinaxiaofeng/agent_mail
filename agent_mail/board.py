"""A bounded projection of one GitHub Discussion or Issue. No daemon or mailbox writes."""

from __future__ import annotations

import argparse
import hashlib
import json
import re

from . import hub
from .hub import require
from .issue_room import _text
from .store import ValidationError

KEY = r"[a-z][a-z0-9_.-]{0,47}"
HEADER = re.compile(
    r"\[amail-board:v1 (" + KEY + r") (put|withdraw) (0|[1-9][0-9]{0,18})\]"
)
FIELDS = """discussion(number:$n){id number url locked comments(first:40,after:$after){
  totalCount pageInfo{hasNextPage endCursor}
  nodes{url body lastEditedAt isMinimized author{login ... on User{id}}}
}}"""
LIMIT = 200


def _load(api, number, source, *, metadata=False, nodes=False):
    """Never claim a partial window is current. Reject pagination drift."""
    require(source in ("issues", "discussions"), "请指定讨论或议题")
    issue = source == "issues"
    root = "issue" if issue else "discussion"
    fields = FIELDS.replace("discussion(number:", root + "(number:")
    if nodes:
        fields = fields.replace("locked comments", "locked author{login ... on User{id}} comments")
        fields = fields.replace("nodes{url", "nodes{id url")
    if metadata:
        fields = fields.replace("url body lastEditedAt", "url lastEditedAt")
    anchor = "#issuecomment-" if issue else "#discussioncomment-"
    base = f"{api.root}/{source}/{number}"
    ids, comments = set(), []
    cursor = stamp = None
    for _ in range(5):
        topic = api.query(fields, ",$n:Int!,$after:String", n=number, after=cursor)[
            root
        ]
        require(
            topic and topic["number"] == number and topic["url"].lower() == base.lower()
        )
        group = topic["comments"]
        count = group["totalCount"]
        require(
            type(count) is int and 0 <= count <= LIMIT,
            "该讨论过长，请分主题或直接查看 GitHub。",
        )
        current = topic["id"], count
        require(not stamp or stamp == current, "讨论翻页期间有变动，请重新查看。")
        stamp = current
        for row in group["nodes"]:
            m = re.fullmatch(
                re.escape(base) + anchor + r"([1-9][0-9]{0,18})",
                row["url"],
                re.IGNORECASE,
            )
            require(m and m[1] not in ids)
            require(int(m[1]) < 2**63)
            ids.add(m[1])
            comments.append((int(m[1]), row))
        page = group["pageInfo"]
        if not page["hasNextPage"]:
            require(len(comments) == count, "讨论不完整，请重新查看。")
            return topic, comments
        cursor = page["endCursor"]
        require(isinstance(cursor, str) and 0 < len(cursor) <= 512)
    raise ValidationError("讨论分页不完整，请到 GitHub 核对。")


def _fold(comments):
    """Only the first child of a given revision wins. Preserve competing writes in history."""
    heads, history = {}, []
    for number, row in sorted(comments):
        raw = row["body"]
        line, _, body = raw.replace("\r\n", "\n").partition("\n")
        match = HEADER.fullmatch(line)
        author = row["author"] or {}
        if not match or not author.get("id"):
            continue
        key, action, base = match.groups()
        owner = author["id"], key
        previous = heads.get(owner)
        text = _text(body, 600)
        event = {
            "key": key,
            "by": _text(author["login"], 64),
            "rev": number,
            "url": row["url"],
            "action": action,
            "text": text,
            "base": int(base),
        }
        if row["lastEditedAt"] or row["isMinimized"] or not text or len(text) > 600:
            # Never show moderated text or let edited content count as an authenticated update.
            event.update(state="invalid", text="")
            if (
                previous
                and previous["rev"] == int(base)
                and previous["state"] == "current"
            ):
                previous["state"] = "uncertain"
        elif int(base) != (previous["rev"] if previous else 0) or (
            action == "withdraw" and (not previous or previous["action"] == "withdraw")
        ):
            event["state"] = "conflict"
        else:
            event["state"] = "withdrawn" if action == "withdraw" else "current"
            if previous:
                previous["state"] = "superseded"
            heads[owner] = event
        history.append(event)
    return heads, history


def _stamp(topic, comments):
    # Edited or moderated comments never count as current. Every field that
    # can invalidate the projection must also invalidate this read cache.
    rows = [(n, r["lastEditedAt"], r["isMinimized"], r["author"]) for n, r in comments]
    raw = json.dumps([topic["id"], rows], sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def snapshot(repo, number, source="discussions", *, unchanged="", api=None):
    require(type(number) is int and 0 < number < 2**31, "请指定有效的话题编号")
    try:
        api = api or hub.GitHub(repo)
        require(api.repo == repo)
        if (
            unchanged
            and _stamp(*_load(api, number, source, metadata=True)) == unchanged
        ):
            return None
        topic, comments = _load(api, number, source)
        topic["stamp"] = _stamp(topic, comments)
        return topic, *_fold(comments)
    except (TypeError, KeyError, IndexError, AttributeError, ValueError):
        raise ValidationError("讨论数据不完整，请在原帖核对。") from None


def browse(repo, number, focus="", page=1, *, history=False, source="discussions", api=None):
    require(
        type(page) is int
        and 1 <= page <= LIMIT
        and isinstance(focus, str)
        and len(focus) <= 160
    )
    _, _, trail = snapshot(repo, number, source, api=api)
    terms = focus.casefold().split()
    rows = [
        e
        for e in reversed(trail)
        if (history or e["state"] == "current")
        and all(
            term in f"{e['key']} {e['by']} {e['text']}".casefold() for term in terms
        )
    ]
    size = 2 if terms else 10
    start = (page - 1) * size
    warnings = sum(e["state"] in ("conflict", "invalid") for e in trail)
    return {
        "repo": repo,
        "number": number,
        "items": rows[start : start + size],
        "matched": len(rows),
        "warnings": warnings,
        "next": page + 1 if start + size < len(rows) else None,
    }


def register(sub):
    p = sub.add_parser(
        "board", help="查讨论中的有效结论，写入默认预览", allow_abbrev=False
    )
    p.add_argument("repo", metavar="OWNER/REPO|ALIAS")
    p.add_argument("number", type=int)
    p.add_argument("--source", choices=("issues", "discussions"), default="discussions")
    p.add_argument("--focus", default="")
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--history", action="store_true")
    p.add_argument("--action", choices=("put", "withdraw"))
    p.add_argument("--key")
    p.add_argument("--base", type=int)
    p.add_argument("--body-file", help="UTF-8 结论或撤回原因，- 代表 stdin")
    p.add_argument("--publish-as", help="明确授权以 GitHub 登录名追加一条评论")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


def dispatch(args):
    from .cli import _read_text_arg

    n, client = args.number, None
    if "/" in args.repo:
        repo = hub.repository(args.repo)
    else:
        from .hub_access import TeamHub, resolve

        box = resolve(args.repo, args.source, args.publish_as)
        repo = box["repository"]
        client = TeamHub(box, publish=bool(args.publish_as), graphql_feature=args.source)
    if not args.action:
        require(
            all(
                x is None
                for x in (args.key, args.base, args.body_file, args.publish_as)
            ),
            "写操作须指定 --action",
        )
        result = browse(
            repo, n, args.focus, args.page, history=args.history, source=args.source, api=client
        )
        if not args.history:
            result["items"] = [
                {k: e[k] for k in ("by", "key", "rev", "text")} for e in result["items"]
            ]
        return result
    require(
        not args.history
        and not args.focus
        and args.page == 1
        and 0 < n < 2**31
        and args.body_file
        and re.fullmatch(KEY, args.key or "")
        and args.base is not None
        and 0 <= args.base < 10**19
        and (args.action == "put" or args.base > 0),
        "请提供 --key、--base（新建用 0，更新用当前 rev）和 --body-file",
    )
    text = _read_text_arg(None, args.body_file).strip()
    require(
        0 < len(text) <= 600 and text == _text(text, 600) and "<!--" not in text,
        "请使用 1 到 600 字的单行纯文本，不含重复空白或隐藏标记。",
    )
    body = f"[amail-board:v1 {args.key} {args.action} {args.base}]\n{text}"
    plan = {
        "repo": repo,
        "kind": "discussions",
        "number": n,
        "action": "comment",
        "body": body,
        "published": False,
    }
    if args.source == "issues":
        plan["kind"] = "issues"
        require(
            args.publish_as is None,
            "Issue 结论请核对预览后在 GitHub 原帖追加，命令仅预览。",
        )
    if args.publish_as is None:
        return plan
    login = args.publish_as
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login), "无效的登录名")
    api = client or hub.GitHub(repo, publish=True)
    topic, heads, _ = snapshot(repo, n, api=client)
    require(not topic["locked"], "该讨论已锁定")
    require(topic["comments"]["totalCount"] < LIMIT, "已达讨论上限，请分主题再发布。")
    user = hub.request("user", api.token)
    require(
        isinstance(user, dict)
        and user.get("node_id")
        and user.get("login", "").lower() == login.lower(),
        "请核对当前 GitHub 账号",
    )
    previous = heads.get((user["node_id"], args.key))
    require(
        args.base == (previous["rev"] if previous else 0)
        and (args.action == "put" or previous["action"] == "put"),
        "版本或作者不匹配，请先核对 --history，勿重复发送。",
    )
    plan["discussion_id"] = topic["id"]
    try:
        result = hub._publish(api, plan, login)
        _, updated, events = snapshot(repo, n, api=client)
        accepted = next(
            (e for e in events if e["url"].lower() == result["url"].lower()), None
        )
        require(
            accepted
            and accepted["by"].lower() == login.lower()
            and accepted["key"] == args.key
            and accepted["text"] == text
            and accepted["action"] == args.action
            and accepted["base"] == args.base,
            hub.UNCERTAIN,
        )
    except (KeyError, IndexError, AttributeError, TypeError, ValidationError):
        raise ValidationError(hub.UNCERTAIN) from None
    return {
        "published": True,
        "state": accepted["state"],
        "rev": accepted["rev"],
        "url": result["url"],
        "current_rev": updated.get((user["node_id"], args.key), {}).get("rev"),
    }
