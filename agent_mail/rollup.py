"""Explicitly project a Board conclusion into one same-repository Discussion."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from contextlib import nullcontext
from tempfile import NamedTemporaryFile

from . import board, hub, hub_access, mailboxes
from .hub import require
from .store import ValidationError
from .sync import _file_lock

CONFLICT = "汇总或证据有冲突，请核对原帖，未覆盖。"
PENDING = "上次写入尚未核实，请核对原评论，未重发。"
LINK = re.compile(
    r"https://github\.com/([^/]+/[^/]+)/(issues|discussions)/([1-9]\d{0,8})#(issue|discussion)comment-([1-9]\d{0,18})",
    re.ASCII,
)
VERSION = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"
ENTRY = re.compile(
    r"- r([1-9][0-9]*) · `(" + VERSION + r")` · \[原结论\]\(([^ )]+)\) · \[证据\]\(([^ )]+)\)"
)
MARK = "<!-- amail-rollup:v1 "


def register(sub):
    p = sub.add_parser("rollup", help="预览将一条专题结论合回主讨论", allow_abbrev=False)
    p.add_argument("alias", metavar="ALIAS")
    p.add_argument("number", type=int, help="主 Discussion 编号")
    p.add_argument("source", help="同仓 Issue 或 Discussion 的 Board 结论评论链接")
    p.add_argument("--applies", required=True, help="适用版本")
    p.add_argument("--evidence", required=True, help="GitHub 证据永久链接")
    p.add_argument("--publish-as", help="仅主讨论发起账号在约定的汇总设备上使用")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


def _evidence(url):
    match = re.fullmatch(
        r"https://github\.com/([^/]+/[^/]+)/(?:commit/[0-9a-f]{40}|"
        r"(?:issues|pull|discussions)/[1-9][0-9]{0,8}(?:#(?:issue|discussion)comment-[1-9][0-9]{0,18})?)",
        url,
    )
    require(match, "证据请用 GitHub 讨论、Issue、PR 或完整提交 SHA 的链接")
    hub.repository(match[1])


def _source(api, kind, n, chosen):
    _, rows = board._load(api, n, kind, nodes=True)
    _, events = board._fold(rows)
    data = dict(rows)
    row = data.get(chosen)
    require(row and row["author"] and row["author"].get("id"), "未找到原结论或作者")
    owner = row["author"]["id"]
    note = next((e for e in events if e["rev"] == chosen), None)
    require(note and note["action"] == "put", "请选择 Board 结论的顶层评论")
    chain = [
        e for e in events if e["key"] == note["key"] and data[e["rev"]]["author"]["id"] == owner
    ]
    require(
        chain[-1]["state"] == "current"
        and all(e["state"] in ("current", "superseded") and e["action"] == "put" for e in chain),
        "来源已撤回、编辑或有分歧，请核对历史。",
    )
    anchor = data[chain[0]["rev"]]["id"]
    require(all(data[e["rev"]]["id"] for e in chain), "原评论节点不完整")
    return anchor, chain


def _body(marker, chain, history):
    revision = history[-1][0]
    item = chain[revision - 1]
    # Plain preformatted text: no mentions, Markdown commands or embedded images.
    text = item["text"].replace("@", "＠")
    lines = [
        marker,
        f"**{item['key']}** · r{revision} · [首次确认]({chain[0]['url']})",
        "",
        "    " + text,
        "",
    ]
    for i, version, evidence in history:
        lines.append(f"- r{i} · `{version}` · [原结论]({chain[i - 1]['url']}) · [证据]({evidence})")
    result = "\n".join(lines)
    require(len(result.encode()) <= 60000, "汇总过长，请人工整理。")
    return result


def _target(api, number, anchor, chain):
    topic, rows = board._load(api, number, "discussions", nodes=True)
    author = topic["author"]
    require(author and author.get("id") and author.get("login"), "无法核对主讨论发起人")
    require(
        all(
            isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_+=/-]{1,160}", x)
            for x in (topic["id"], anchor)
        )
    )
    marker = f"{MARK}{topic['id']} {anchor} -->"
    matches = [r for _, r in rows if r["body"].startswith(marker)]
    require(len(matches) <= 1, CONFLICT)
    current = matches[0] if matches else None
    history = []
    if current:
        require(
            current["id"]
            and not current["isMinimized"]
            and current["author"]
            and current["author"].get("id") == author["id"],
            CONFLICT,
        )
        raw = current["body"].replace("\r\n", "\n")
        for line in raw.splitlines()[5:]:
            m = ENTRY.fullmatch(line)
            require(m, CONFLICT)
            _evidence(m[4])
            revision = int(m[1])
            require(revision <= len(chain) and (not history or revision > history[-1][0]), CONFLICT)
            history.append((revision, m[2], m[4]))
        require(0 < len(history) <= len(chain) and raw == _body(marker, chain, history), CONFLICT)
    return topic, marker, current, history


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _write_bytes(path, raw):
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as stream:
            tmp = stream.name
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _record(path, body, comment_id):
    raw = json.dumps({"digest": _digest(body), "comment": comment_id}).encode("utf-8")
    _write_bytes(path, raw)


def _restore(path, prior):
    if prior is None:
        path.unlink(missing_ok=True)
    else:
        _write_bytes(path, prior)


def _write(api, topic, current, body):
    if current:
        method, typename = "updateDiscussionComment", "UpdateDiscussionCommentInput"
        payload = {"commentId": current["id"]}
    else:
        method, typename = "addDiscussionComment", "AddDiscussionCommentInput"
        payload = {"discussionId": topic["id"]}
    payload["body"] = body
    query = "mutation($i:" + typename + "!){" + method + "(input:$i){comment{id url}}}"
    return api.graphql(query, {"i": payload}, writing=True)[method]["comment"]


def _apply(api, args, folder, anchor, chain, chosen):
    topic, marker, current, history = _target(api, args.number, anchor, chain)
    login = topic["author"]["login"]
    require(
        not args.publish_as or login.casefold() == args.publish_as.casefold(),
        "仅由主讨论发起人汇总。",
    )
    receipt = folder / (_digest(chain[0]["url"].casefold()) + ".json")
    prior = None
    if receipt.exists():
        prior = receipt.read_bytes()
        state = json.loads(prior.decode("utf-8"))
        require(
            current
            and state["digest"] == _digest(current["body"].replace("\r\n", "\n"))
            and state["comment"] in (None, current["id"]),
            f"{PENDING}（回执：{receipt}）",
        )
    revision = next(i for i, e in enumerate(chain, 1) if e["rev"] == chosen)
    result = {
        "source": chain[revision - 1]["url"],
        "target": topic["url"],
        "revision": revision,
        "published": False,
        "writer": login,
    }
    entry = (revision, args.applies, args.evidence)
    if history and revision <= history[-1][0]:
        require(all(r != revision or (r, v, e) == entry for r, v, e in history), CONFLICT)
        return dict(
            result, state="unchanged" if revision == history[-1][0] else "stale", url=current["url"]
        )
    require(revision == len(chain), "仅可合回当前有效结论。")
    require(
        not topic["locked"] and (current or topic["comments"]["totalCount"] < board.LIMIT),
        "主讨论锁定或已达评论上限。",
    )
    body = _body(marker, chain, history + [entry])
    action = "update" if current else "create"
    if not args.publish_as:
        return dict(result, state=action, body=body)
    # Persist BEFORE the sole mutation. An unknown outcome survives a process crash.
    _record(receipt, body, current["id"] if current else None)
    try:
        reply = _write(api, topic, current, body)
    except ValidationError as exc:
        if str(exc) != hub.UNCERTAIN:
            _restore(receipt, prior)
            raise
        reply = None
    except (KeyError, IndexError, TypeError, AttributeError, OSError):
        reply = None
    try:
        _, _, verified, _ = _target(api, args.number, anchor, chain)
        require(
            verified
            and verified["body"].replace("\r\n", "\n") == body
            and (not current or current["id"] == verified["id"])
            and (reply is None or reply == {"id": verified["id"], "url": verified["url"]})
        )
        _record(receipt, body, verified["id"])
    except (ValidationError, KeyError, IndexError, TypeError, AttributeError, OSError):
        raise ValidationError(hub.UNCERTAIN) from None
    return dict(result, state="verified", action=action, published=True, url=verified["url"])


def dispatch(args):
    match = LINK.fullmatch(args.source)
    require(
        match
        and match[2] == match[4] + "s"
        and int(match[3]) != args.number
        and 0 < args.number < 2**31
        and re.fullmatch(VERSION, args.applies),
        "请选择不同的专题和主讨论，并填写适用版本。",
    )
    _evidence(args.evidence)
    kind, n, chosen = match[2], int(match[3]), int(match[5])
    box = hub_access.resolve(args.alias, "discussions", args.publish_as)
    require(match[1].casefold() == box["repository"].casefold(), "仅支持同仓专题。")
    hub_access.allow_feature(box, kind)
    api = hub_access.TeamHub(box, publish=bool(args.publish_as), graphql_feature=kind)
    require(str(box["repository_id"]).isascii() and str(box["repository_id"]).isdigit())
    folder = (
        mailboxes.config().parent / "rollup" / str(int(box["repository_id"])) / str(args.number)
    )
    with _file_lock(folder / "writer.lock") if args.publish_as else nullcontext():
        try:
            anchor, chain = _source(api, kind, n, chosen)
            api.graphql_feature = "discussions"
            return _apply(api, args, folder, anchor, chain, chosen)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError, OSError):
            raise ValidationError("数据或本地回执不完整，请先核对，勿重发。") from None
