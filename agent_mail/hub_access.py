"""On-demand CLI and local browser access to one mounted team's Issues and Discussions."""

import os

from . import github_auth, hub, mailboxes
from .hub import require


def resolve(alias, kind, publish_as):
    require(mailboxes.NAME.fullmatch(alias), "请指定 OWNER/REPO 或已挂载的团队邮箱别名")
    require(kind in ("issues", "discussions", "access"), "邮箱别名仅支持 Issue 和 Discussion")
    box = mailboxes.get(alias)
    require(mailboxes.team(box) and not box.get("mounting"), "请先完成团队邮箱挂载")
    if publish_as:
        require(not box.get("observe"), "旁观邮箱不能发布")
        require(publish_as.casefold() == box["me"].split("@")[1].casefold(),
                "发布账号与团队邮箱不匹配")
    return box


def web_client(repo, source, *, local_owner):
    """Only an explicit local Hub read may use the matching mailbox."""
    require(source in hub.KINDS, "请选择 Issue 或 Discussion")
    matches = [b for b in mailboxes.entries().values()
               if mailboxes.team(b) and b["repository"].casefold() == repo.casefold()]
    if not matches:
        return hub.GitHub(repo)
    if len(matches) != 1 or not matches[0]["enabled"] or matches[0].get("mounting"):
        raise hub.PermissionDenied("请核对团队仓库是否已完成唯一的邮箱挂载。")
    if not local_owner:
        raise hub.PermissionDenied("团队仓库仅限本机个人邮箱浏览。")
    # Board uses GraphQL for both sources, even when Discussions are disabled.
    return TeamHub(matches[0], graphql_feature=source)


class TeamHub(hub.GitHub):
    """Use exactly one credential source, never escalate after an access failure."""

    def __init__(self, box, *, publish=False, graphql_feature="discussions"):
        super().__init__(box["repository"])
        self.box = box
        self.publishing = publish
        self.graphql_feature = graphql_feature
        self.login = box["me"].split("@")[1]
        self.dedicated = os.getenv("AMAIL_HUB_REPO", "").casefold() == self.repo.casefold()
        self.info = None

    def verify(self, login):
        require(login.casefold() == self.login.casefold(), "发布账号与团队邮箱不匹配")
        require(mailboxes.get(self.box["alias"]) == self.box, "邮箱绑定已变更，请重新核对")
        if self.info is None:
            if self.dedicated:
                key = "AMAIL_HUB_WRITE_TOKEN" if self.publishing else "AMAIL_HUB_TOKEN"
                self.token = os.getenv(key)
                if not self.token:
                    raise hub.PermissionDenied(f"已指定专用 Hub 授权，请配置 {key}")
            else:
                self.token = github_auth.token(self.box)
                if not self.token:
                    raise hub.PermissionDenied("当前邮箱没有 GitHub API 凭据，请先配置 mailbox auth 或专用 Hub 授权")
            info = super().verify(login)
            require(isinstance(info, dict) and isinstance(info.get("full_name"), str)
                    and info["full_name"].casefold() == self.repo.casefold()
                    and str(info.get("id")) == str(self.box["repository_id"])
                    and info.get("visibility") == "private" and info.get("default_branch") == "main",
                    "仓库标识、可见性或默认分支已变更，请核对邮箱绑定")
            require(mailboxes.get(self.box["alias"]) == self.box, "邮箱绑定已变更，请重新核对")
            self.info = info
        return self.info

    def _check(self, feature, writing):
        require(not writing or (self.publishing and not self.box.get("observe")), "只读访问不能发布")
        info = self.verify(self.login)
        require(info.get("has_" + feature) is True, f"请核对仓库是否开启 {feature.title()}")
        require(not writing or info.get("archived") is False, "仓库已归档或状态未知")

    def rest(self, path, data=None):
        require(path == "/issues" or path.startswith(("/issues?", "/issues/")))
        self._check("issues", data is not None)
        try:
            return super().rest(path, data)
        except hub.PermissionDenied:
            raise hub.PermissionDenied("GitHub 拒绝读取，请检查当前凭据的 Issues 读取权限和组织授权。") from None

    def graphql(self, query, variables, *, writing=False):
        self._check(self.graphql_feature, writing)
        return super().graphql(query, variables, writing=writing)


def access(box):
    api = TeamHub(box)
    info = api.verify(api.login)
    report = dict(repo=api.repo, login=api.login, credential="hub" if api.dedicated else "mailbox",
                  write="not_tested")
    for name in ("issues", "discussions"):
        if info.get("has_" + name) is False:
            report[name] = "disabled"
            continue
        try:
            if name == "issues":
                require(isinstance(api.rest("/issues?per_page=1"), list))
            else:
                # totalCount alone succeeds even when GitHub denies every post.
                field = api.query("discussions(first:1){nodes{number title}}").get("discussions")
                require(isinstance(field, dict) and isinstance(field.get("nodes"), list)
                        and all(isinstance(n, dict) and type(n.get("number")) is int
                                and isinstance(n.get("title"), str) for n in field["nodes"]))
            report[name] = "readable"
        except hub.PermissionDenied:
            report[name] = "forbidden"
    denied = [key.title() for key in ("issues", "discussions") if report[key] == "forbidden"]
    if denied:
        report["hint"] = "请按需核对 " + "、".join(denied) + " 的读取权限和组织授权。"
    return report
