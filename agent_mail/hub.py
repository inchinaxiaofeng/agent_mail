"""Explicit, repository-scoped GitHub views. No mail content, listener or model access."""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import urllib.error
import urllib.request

from .issue_room import _NoRedirect, _text, MAX_BYTES
from .store import ValidationError

REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")
KINDS = ("issues", "discussions")
SHA = re.compile(r"[0-9a-f]{40}")
SIZE = 20
UNCERTAIN = "写入结果未确认，请先在 GitHub 核对，勿重复提交。"
NOT_MODIFIED = object()


def require(ok, message="GitHub 数据与请求不匹配"):
    if not ok:
        raise ValidationError(message)


def repository(repo):
    require(isinstance(repo, str) and REPO.fullmatch(repo)
            and repo.split("/")[1] not in (".", ".."), "仓库格式为 OWNER/REPO")
    return repo


class PermissionDenied(ValidationError):
    """GitHub denied a read. Never infer a missing grant from a timeout or 404."""


def request(path, token, payload=None, *, writing=False, etag=None, return_etag=False):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "agent-mail-hub"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if etag and isinstance(etag, str) and not writing:
        headers["If-None-Match"] = etag
    req = urllib.request.Request("https://api.github.com/" + path, headers=headers,
                                 data=json.dumps(payload).encode() if payload is not None else None)
    if token:
        # Hosted runners may supply an opaque, segmented bearer token.
        require(isinstance(token, str) and len(token) <= 8192 and
                re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token), "无效的 GitHub 凭据格式")
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=15) as response:
            raw = response.read(MAX_BYTES + 1)
            require(len(raw) <= MAX_BYTES, UNCERTAIN if writing else "页面过大，请到 GitHub 查看")
            parsed = json.loads(raw)
            if return_etag:
                return parsed, (response.headers.get("ETag") or "")
            return parsed
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 304 and not writing:
                if return_etag:
                    return NOT_MODIFIED, (exc.headers.get("ETag") or etag or "")
                return NOT_MODIFIED
            if exc.code in (429, 403) and (exc.headers.get("X-RateLimit-Remaining") == "0"
                                          or exc.headers.get("Retry-After")):
                raise ValidationError("GitHub 限流，稍后再查看。") from None
            if not writing and exc.code == 403:
                raise PermissionDenied("GitHub 拒绝读取，请核对账号、仓库授权和组织策略。") from None
            if writing and exc.code >= 500:
                raise ValidationError(UNCERTAIN) from None
            raise ValidationError(f"GitHub HTTP {exc.code}，请检查仓库、权限和目标是否已存在。") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise ValidationError(UNCERTAIN if writing else "读取 GitHub 失败，请稍后再试。") from None


class GitHub:
    def __init__(self, repo, *, publish=False):
        self.repo = repository(repo)
        self.root = "https://github.com/" + repo
        self.token = ""
        if os.getenv("AMAIL_HUB_REPO", "").lower() == repo.lower():
            self.token = os.getenv("AMAIL_HUB_WRITE_TOKEN" if publish else "AMAIL_HUB_TOKEN", "")
        if publish:
            require(self.token, "先单独指定 AMAIL_HUB_REPO 和 AMAIL_HUB_WRITE_TOKEN")

    def verify(self, login):
        user = request("user", self.token)
        require(isinstance(user, dict) and isinstance(user.get("login"), str)
                and user["login"].casefold() == login.casefold(), "GitHub 登录名不匹配")
        return request("repos/" + self.repo, self.token)

    def rest(self, path, data=None, *, etag=None, return_etag=False):
        if etag is not None or return_etag:
            return request(
                "repos/" + self.repo + path,
                self.token,
                data,
                writing=data is not None,
                etag=etag,
                return_etag=return_etag,
            )
        return request("repos/" + self.repo + path, self.token, data, writing=data is not None)

    def graphql(self, query, variables, *, writing=False):
        require(self.token, "讨论读取需要 AMAIL_HUB_REPO 与 AMAIL_HUB_TOKEN，也可直接打开 GitHub。")
        result = request("graphql", self.token, dict(query=query, variables=variables), writing=writing)
        if isinstance(result, dict) and isinstance(result.get("errors"), list):
            data = result.get("data")
            if not writing or not isinstance(data, dict) or not any(data.values()):
                types = [e.get("type") for e in result["errors"] if isinstance(e, dict)]
                if "RATE_LIMITED" in types:
                    raise ValidationError("GitHub 限流，稍后再查看。")
                if "FORBIDDEN" in types:
                    feature = getattr(self, "graphql_feature", "discussions").title()
                    action = "写入" if writing else "读取"
                    raise PermissionDenied(
                        f"GitHub 拒绝{action}，请检查当前凭据的 {feature} {action}权限和组织授权。"
                    )
        require(isinstance(result, dict) and not result.get("errors") and result.get("data"),
                UNCERTAIN if writing else "请核对仓库是否启用 Discussions 及访问权限。")
        return result["data"]

    def query(self, fields, extra="", **params):
        owner, name = self.repo.split("/")
        data = self.graphql("query($owner:String!,$name:String!" + extra +
                            "){repository(owner:$owner,name:$name){nameWithOwner " + fields + "}}",
                            dict(owner=owner, name=name, **params))
        obj = data.get("repository")
        require(obj and obj["nameWithOwner"].lower() == self.repo.lower(), "未找到指定仓库")
        return obj


def summary(body):
    lines = (re.sub(r"^[#>*\s-]+", "", ln) for ln in (body or "").splitlines())
    return _text(next((ln for ln in lines if ln and not ln.startswith(("<!--", "```"))), ""), 108)


def acceptance(body):
    match = re.search(r"(?im)^#{1,4}\s*(?:验收标准|acceptance criteria)\s*\n([\s\S]*?)(?=\n#|\Z)", body or "")
    return _text(match[1], 320) if match else ""


def card(api, kind, row, detail=False):
    issue = kind == "issues"
    number = row["number"]
    require(type(number) is int and number > 0 and "pull_request" not in row)
    url = f"{api.root}/{kind}/{number}"
    require(row["html_url" if issue else "url"].lower() == url.lower())
    body = row.get("body") or ""
    user = row.get("user" if issue else "author") or {}
    out = dict(kind=kind, number=number, title=_text(row["title"], 130),
               by=_text(user.get("login"), 60) or "unknown", url=url, summary=summary(body),
               updated=str(row.get("updated_at") or row.get("updatedAt") or ""),
               comment_count=(row["comments"] if type(row.get("comments")) is int
                              else int(row["comments"].get("totalCount") or 0)
                              if isinstance(row.get("comments"), dict) else 0))
    if issue:
        out.update(assignees=[_text(u["login"], 50) for u in row["assignees"]],
                   acceptance=acceptance(body), state=row["state"])
    else:
        out.update(category=_text(row["category"]["name"], 60), answered=bool(row.get("answer")))
    if detail:
        out["body"] = _text(body, 3500)
    return out


FIELDS = "number url title body updatedAt author{login} category{name} answer{id}"
COMMENT = "url body author{login}"


def read_page(api, kind, number, page, cursor):
    require(isinstance(kind, str) and kind in KINDS and type(page) is int and 1 <= page <= 10000, "页号或类型无效")
    require(type(number) is int and 0 <= number < 10**15, "无效的编号")
    require(isinstance(cursor, str) and len(cursor) <= 512, "无效的游标")
    require(not cursor or kind == "discussions", "只有 Discussion 使用游标")
    require(kind != "discussions" or page == 1, "Discussion 翻页请使用 --cursor")
    out = dict(repo=api.repo, kind=kind, items=[], next=None, url=api.root + "/" + kind)
    if kind == "discussions":
        args = "(first:20,after:$after)"
        nodes = "pageInfo{hasNextPage endCursor} nodes{"
        if number:
            fields = ("discussion(number:$n){" + FIELDS + " comments" + args + "{totalCount " + nodes +
                      COMMENT + " replies(first:5){totalCount nodes{" + COMMENT + "}}}}}")
            obj = api.query(fields, ",$after:String,$n:Int!", n=number, after=cursor or None)["discussion"]
            require(obj and obj["number"] == number, "未找到讨论")
            item = card(api, kind, obj, True)
            out["items"] = [item]
            out["comments"] = []
            group = obj["comments"]
            for comment in group["nodes"]:
                for depth, note in [(0, comment)] + [(1, n) for n in comment["replies"]["nodes"]]:
                    require(re.fullmatch(re.escape(item["url"]) + r"#discussioncomment-\d+", note["url"], re.I))
                    out["comments"].append(dict(depth=depth, url=note["url"], text=_text(note["body"], 650),
                                                by=_text((note.get("author") or {}).get("login"), 60)))
                if comment["replies"]["totalCount"] > 5:
                    out["more_replies"] = True
        else:
            group = api.query("discussions(first:20,after:$after,orderBy:{field:UPDATED_AT,direction:DESC}){" +
                              nodes + FIELDS + " comments{totalCount}}}", ",$after:String", after=cursor or None)["discussions"]
            out["items"] = [card(api, kind, row) for row in group["nodes"]]
        if group["pageInfo"]["hasNextPage"]:
            out["next"] = group["pageInfo"]["endCursor"]
        return out
    args = f"?per_page={SIZE}&page={page}"
    if number:
        row = api.rest(f"/issues/{number}")
        require(row["number"] == number)
        item = card(api, kind, row, True)
        out["items"].append(item)
        out["comments"] = []
        rows = api.rest(f"/issues/{number}/comments" + args) if row["comments"] else []
        for r in rows:
            require(r["html_url"].lower() == f"{item['url']}#issuecomment-{int(r['id'])}".lower())
            out["comments"].append(dict(depth=0, url=r["html_url"], text=_text(r["body"], 650),
                                        by=_text((r.get("user") or {}).get("login"), 60)))
    else:
        rows = api.rest("/issues" + args + "&state=open&sort=updated")
        out["items"] = [card(api, kind, r) for r in rows if "pull_request" not in r]
    if len(rows) == SIZE:
        out["next"] = page + 1
    return out


def browse(repo, kind="issues", number=0, page=1, cursor="", focus="", blocked="", *, api=None):
    """Only score the requested page. No focus, symptom or local watch goes to GitHub."""
    require(all(isinstance(x, str) and len(x) <= 160 for x in (focus, blocked)),
            "仅接受简短的检索词")
    require(not blocked or len(blocked.strip()) >= 8,
            "请提供至少 8 个字符的具体错误特征")
    require(not (number and (focus or blocked)), "详情和筛选请分开使用")
    api = api or GitHub(repo)
    require(api.repo == repo)
    try:
        result = read_page(api, kind, number, page, cursor)
    except (TypeError, KeyError, AttributeError, IndexError):
        raise ValidationError("GitHub 数据不完整，打开原帖核对。") from None
    if not (focus or blocked):
        return result
    terms = set(focus.casefold().split())
    matches = []
    for item in result["items"]:
        text = " ".join(item.get(k, "") for k in ("title", "summary", "acceptance")).casefold()
        hit = bool(blocked and blocked.strip().casefold() in text)
        score = sum(term in text for term in terms)
        if hit or score:
            matches.append((score + (100 if hit else 0), item))
            if hit and item.get("answered"):
                item["hint"] = "同一错误已有采纳答案，请核对"
    ranked = sorted(matches, key=lambda v: -v[0])
    # Multiple plausible answers are ambiguous. Keep results but don't prompt.
    if sum("hint" in item for _, item in ranked) > 1:
        for _, item in ranked:
            item.pop("hint", None)
    result["items"] = [item for _, item in ranked[:2]]
    result["matched"] = len(matches)
    return result


def register(sub):
    p = sub.add_parser("hub", help="GitHub 协作 · 按需浏览，写操作默认只预览", allow_abbrev=False)
    p.add_argument("repo", metavar="OWNER/REPO|ALIAS", help="完整仓库名，或显式使用已挂载团队邮箱的授权")
    p.add_argument("kind", choices=(*KINDS, "access"), help="access 只检查团队邮箱的读取能力")
    p.add_argument("number", type=int, nargs="?", default=0)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--cursor", default="")
    p.add_argument("--focus", default="", help="本页本地筛选，最多两条")
    p.add_argument("--blocked", default="", help="精确匹配错误片段，不传给 GitHub")
    p.add_argument("--action", choices=("create", "claim", "comment"))
    for key in ("title", "body-file", "accept", "category", "publish-as"):
        p.add_argument("--" + key, default="", help={
            "accept": "Issue 验收标准", "category": "Discussion 分类 slug",
            "publish-as": "明确授权以此 GitHub 登录名执行一次写入",
            "body-file": "UTF-8 路径，- 代表 stdin",
        }.get(key))


def _plan(args):
    """Validate all local fields before reading stdin or accessing GitHub."""
    action, kind, n = args.action, args.kind, args.number
    require(not (args.focus or args.blocked or args.cursor or args.page != 1),
            "预览或写入时请移除筛选、分页参数")
    fields = {"title", "body_file", "accept", "category"}
    rules = {("issues", "create"): {"title", "body_file", "accept"},
             ("discussions", "create"): {"title", "body_file", "category"},
             ("issues", "claim"): set(), ("issues", "comment"): {"body_file"},
             ("discussions", "comment"): {"body_file"}}
    required = rules.get((kind, action))
    require(required is not None and (n == 0 if action == "create" else 0 < n < 10**15),
            "创建不指定编号，认领或评论须指定原议题编号")
    require({k for k in fields if getattr(args, k)} == required,
            "所需参数：" + " ".join("--" + k.replace("_", "-") for k in sorted(required)))
    plan = dict(repo=repository(args.repo), action=action, kind=kind, number=n, published=False)
    if args.title:
        require(args.title.strip() and len(args.title) <= 200, "需要简短标题")
        plan["title"] = args.title.strip()
    if args.category:
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", args.category), "请提供分类 slug")
        plan["category"] = args.category
    if args.body_file:
        from .cli import _read_text_arg
        body = _read_text_arg(None, args.body_file).strip()
        require(body, "正文不能为空")
        if args.accept:
            require(args.accept.strip() and not acceptance(body), "请只用 --accept 提供验收标准")
            body += "\n\n## 验收标准\n" + args.accept.strip()
        require(len(body.encode()) <= 60000, "正文太长")
        plan["body"] = body
    return plan


def _publish(api, plan, login):
    """One create, additive self-assignment or comment. Never edit, force, delete or retry."""
    require(plan["kind"] in KINDS, "无效的协作区类型")
    info = api.verify(login)
    require(info["full_name"].casefold() == api.repo.casefold() and not info["archived"],
            "仓库已迁移或归档")
    kind, action, n = plan["kind"], plan["action"], plan["number"]
    base = api.root + "/" + kind
    if kind == "issues":
        if action == "create":
            obj = api.rest("/issues", dict(title=plan["title"], body=plan["body"]))
            n = obj["number"]
            require(type(n) is int and n > 0 and "pull_request" not in obj, UNCERTAIN)
        else:
            path = f"/issues/{n}"
            issue = api.rest(path)
            require(card(api, kind, issue)["number"] == n and issue["state"] == "open"
                    and not issue["locked"], "仅限开放且未锁定的 Issue")
            if action == "claim":
                if any(a["login"].lower() == login.lower() for a in issue["assignees"]):
                    return dict(url=f"{base}/{n}", existing=True)
                obj = api.rest(path + "/assignees", {"assignees": [login]})
                require(any(a["login"].lower() == login.lower() for a in obj["assignees"]),
                        "GitHub 未确认认领，检查参与权限和当前负责人。")
            else:
                obj = api.rest(path + "/comments", dict(body=plan["body"]))
                require(type(obj["id"]) is int, UNCERTAIN)
                base_url = f"{base}/{n}#issuecomment-{obj['id']}"
                require(obj["html_url"].lower() == base_url.lower(), UNCERTAIN)
                return dict(url=base_url)
        url = f"{base}/{n}"
        require(obj["html_url"].lower() == url.lower(), UNCERTAIN)
        return dict(url=url)
    if action == "create":
        obj = api.query("id discussionCategories(first:100){nodes{id slug}}")
        category = next((c["id"] for c in obj["discussionCategories"]["nodes"]
                         if c["slug"] == plan["category"]), None)
        require(category, "未找到讨论分类，请检查 slug")
        args = dict(repositoryId=obj["id"], categoryId=category, title=plan["title"], body=plan["body"])
        result = api.graphql("mutation($i:CreateDiscussionInput!){createDiscussion(input:$i)"
                             "{discussion{number url}}}", {"i": args}, writing=True)["createDiscussion"]["discussion"]
        require(type(result["number"]) is int and result["number"] > 0, UNCERTAIN)
        url = f"{base}/{result['number']}"
        require(result["url"].lower() == url.lower(), UNCERTAIN)
        return dict(url=url)
    obj = api.query("discussion(number:$n){id number url locked}", ",$n:Int!", n=n)["discussion"]
    require(obj and obj["number"] == n and obj["url"].lower() == f"{base}/{n}".lower() and not obj["locked"])
    require(plan.get("discussion_id",obj["id"]) == obj["id"], "目标讨论已变更")
    result = api.graphql("mutation($i:AddDiscussionCommentInput!){addDiscussionComment(input:$i)"
                         "{comment{url}}}", {"i": dict(discussionId=obj["id"], body=plan["body"])},
                         writing=True)["addDiscussionComment"]["comment"]
    require(re.fullmatch(re.escape(f"{base}/{n}") + r"#discussioncomment-\d+", result["url"], re.I), UNCERTAIN)
    return dict(url=result["url"])


def dispatch(args):
    box = None
    if "/" not in args.repo:
        from .hub_access import TeamHub, access, resolve
        box = resolve(args.repo, args.kind, args.publish_as)
        args = argparse.Namespace(**{**vars(args), "repo": box["repository"]})
    if args.kind == "access":
        require(box and not any((args.number, args.action, args.publish_as, args.title, args.body_file,
                                  args.accept, args.category, args.focus, args.blocked, args.cursor,
                                  args.page != 1)),
                "只读检查用法：amail hub ALIAS access")
        return access(box)
    if not args.action:
        require(not any((args.title, args.body_file, args.accept, args.category, args.publish_as)), "写操作需要指定 --action")
        result = browse(args.repo, args.kind, args.number, args.page, args.cursor,
                        args.focus, args.blocked, api=TeamHub(box) if box else None)
        if args.focus or args.blocked:
            # Discovery never needs the complete issue description or acceptance checklist.
            result.pop("url", None)
            for item in result["items"]:
                for key in ("kind", "acceptance", "category", "state", "answered", "assignees"):
                    item.pop(key, None)
        return result
    plan = _plan(args)
    if not args.publish_as:
        return plan
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", args.publish_as), "无效的登录名")
    try:
        api = TeamHub(box, publish=True) if box else GitHub(args.repo, publish=True)
        result = _publish(api, plan, args.publish_as)
    except (TypeError, KeyError, AttributeError, IndexError):
        raise ValidationError(UNCERTAIN) from None
    return dict(published=not result.get("existing"), login=args.publish_as, **result)
