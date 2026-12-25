"""Opt-in GitHub issue reader. No mailbox, model, persisted content or outbound comments."""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.request

from .store import ValidationError

LINK = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]{0,18})"
    r"/?(?:#issuecomment-([1-9][0-9]{0,18}))?"
)
PAGE = 5
MAX_BYTES = 2_000_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _get(path):
    req = urllib.request.Request("https://api.github.com/repos/" + path,
                                 headers={"Accept": "application/vnd.github+json",
                                          "User-Agent": "amail-room"})
    token = os.getenv("AMAIL_ROOM_TOKEN")
    if token:
        if not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
            raise ValidationError("Invalid AMAIL_ROOM_TOKEN")
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=12) as response:
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValidationError("GitHub response too large. Open the exact comment link.")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 429 or (exc.code == 403 and
                    (exc.headers.get("X-RateLimit-Remaining") == "0" or exc.headers.get("Retry-After"))):
                raise ValidationError("GitHub 请求受限，请稍后重试。") from None
            if exc.code in (401, 403, 404):
                raise ValidationError("请检查链接和访问权限。私有仓需要 AMAIL_ROOM_TOKEN。") from None
            raise ValidationError(f"GitHub HTTP {exc.code}，请核对原链接。") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise ValidationError("GitHub 暂时不可用或返回了无效数据。") from None


def _text(value, size):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError("Invalid GitHub text")
    # Plain text only. Strip terminal escapes, bidi controls and embedded newlines.
    plain = " ".join("".join(c if c.isprintable()
                             else " " for c in value).split())
    return plain if len(plain) <= size else plain[:size] + "…"


def _comment(data, base, size, expected=None):
    if not isinstance(data, dict):
        raise ValidationError("Invalid comment")
    cid = data.get("id")
    url = f"{base}#issuecomment-{cid}"
    if (type(cid) is not int or cid < 1 or (expected is not None and expected != cid)
            or data.get("html_url") != url):
        raise ValidationError("评论与指定 Issue 不匹配。")
    author = data.get("user") or {}
    if not isinstance(author, dict):
        raise ValidationError("Invalid comment author")
    row = {"url": url, "by": _text(author.get("login"), 80) or "unknown",
           "text": _text(data.get("body"), size)}
    # Quoted links are navigation hints only. Never follow or route by a peer's text.
    first = (data.get("body") or "").partition("\n")[0]
    quote = re.fullmatch(r"\[回复原文\]\(([^)]+)\)", first)
    if quote and LINK.fullmatch(quote[1]) and quote[1].partition("#")[0] == base and quote[1] != url:
        row["reference"] = quote[1]
        row["text"] = _text(data["body"].partition("\n")[2], size)
    return row


def preview(url, draft=None):
    match = LINK.fullmatch(url)
    if not match or match[1].split("/")[1] in (".", ".."):
        raise ValidationError("请使用 https://github.com/OWNER/REPO/issues/编号 或该页的评论链接。")
    repo, number, focus = match.groups()
    path = f"{repo}/issues/{number}"
    issue = _get(path)
    if not isinstance(issue, dict) or "pull_request" in issue:
        raise ValidationError("讨论室仅支持 Issue，PR 请在原评审页查看。")
    base = issue.get("html_url")
    count = issue.get("comments")
    if (not isinstance(base, str) or base.lower() != ("https://github.com/" + path).lower()
            or issue.get("number") != int(number) or issue.get("state") not in ("open", "closed")
            or type(count) is not int or count < 0):
        raise ValidationError("Issue 与原链接不匹配。")
    if focus:
        comment = _comment(_get(f"{repo}/issues/comments/{focus}"), base, 2400, int(focus))
    if draft is not None:
        if issue.get("locked") is not False:
            raise ValidationError("讨论已锁定或状态未知。")
        if draft.isatty():
            raise ValidationError("请通过标准输入提供草稿，内容仅在本机输出。")
        body = draft.read(16001)
        if not body.strip() or len(body) > 16000 or any(not c.isprintable() and c not in "\n\t\r" for c in body):
            raise ValidationError("草稿须为 1 至 16000 字的纯文本。")
        parent = comment["url"] if focus else base
        return {"mode": "local-draft", "parent": parent,
                "markdown": f"[回复原文]({parent})\n\n{body.strip()}"}
    out = {"mode": "read-only", "url": base, "state": issue["state"],
           "title": _text(issue.get("title"), 180), "topic": _text(issue.get("body"), 480),
           "total": count, "locked": issue.get("locked") is not False}
    if focus:
        out["comments"] = [comment]
    else:
        # Fetch at most two short pages. Never scan a large issue to see the latest comments.
        last = (count + PAGE - 1) // PAGE
        pages = [last] if count else []
        if last > 1 and count % PAGE:
            pages.insert(0, last - 1)
        rows = []
        for page in pages:
            batch = _get(f"{path}/comments?per_page={PAGE}&page={page}")
            if not isinstance(batch, list):
                raise ValidationError("Invalid comment page")
            rows.extend(_comment(row, base, 220) for row in batch)
        if len({row["url"] for row in rows}) != len(rows) or len(rows) != min(count, count % PAGE + PAGE):
            raise ValidationError("讨论在读取时有变化，请重新查看。")
        out["comments"] = rows[-PAGE:]
    return out


def render(data):
    if data["mode"] == "local-draft":
        return data["markdown"]
    lines = [f'{data["title"]}  [{data["state"]}]  ·  共 {data["total"]} 条评论',
             data["url"], data["topic"]]
    for item in data["comments"]:
        lines.extend(("", f'{item["by"]}  {item["url"]}', item["text"]))
        if item.get("reference"):
            lines.append("引用 " + item["reference"])
    return "\n".join(lines)
