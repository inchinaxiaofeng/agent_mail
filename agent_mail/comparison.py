"""Bounded read-only comparison of PRs and workflow runs selected by the operator."""

from __future__ import annotations

import re

from . import hub
from .hub import require
from .store import ValidationError

PR = """{ number baseRefOid headRefOid state isDraft
    closingIssuesReferences(first:30){nodes{id}}
}"""


def register(sub):
    p = sub.add_parser(
        "compare", allow_abbrev=False, help="按指定 Issue、基线和预算核对 PR 与 Actions，仅读取"
    )
    p.add_argument("repo", metavar="OWNER/REPO")
    p.add_argument("issue", type=int)
    p.add_argument("--base", required=True, help="基线提交的完整 SHA")
    p.add_argument("--workflow", required=True, type=int, help="验收 workflow 编号")
    p.add_argument("--budget", required=True, type=int, help="每个方案的 token 上限")
    p.add_argument("--candidate", required=True, action="append", metavar="PR:RUN:TOKENS")
    p.add_argument("--json", action="store_true", default=False)


def _snapshot(api, issue, rows):
    # Inputs are validated integers. No repository text can initiate another request.
    fields = "issue(number:$issue){id number title body updatedAt} " + " ".join(
        f"p{n}:pullRequest(number:{n})" + PR for n, _, _ in rows
    )
    return api.query(fields, ",$issue:Int!", issue=issue)


def _check(api, source, pr, run_id, workflow, base):
    require(source and source["number"] == pr)
    head = source["headRefOid"]
    require(hub.SHA.fullmatch(head))
    if source["baseRefOid"] != base:
        return "base-changed"
    if source["state"] != "OPEN" or source["isDraft"]:
        return "not-ready"
    run = api.rest(f"/actions/runs/{run_id}")
    require(run["id"] == run_id and run["repository"]["full_name"].lower() == api.repo.lower())
    if run["workflow_id"] != workflow or run["event"] != "pull_request":
        return "wrong-workflow"
    if run["head_sha"] != head:
        return "head-changed"
    if not any(
        link["number"] == pr and link["base"]["sha"] == base and link["head"]["sha"] == head
        for link in run["pull_requests"]
    ):
        return "unverified-link"
    if run["status"] != "completed":
        return "pending"
    return "passed" if run["conclusion"] == "success" else "not-passed"


def compare(repo, issue, base, workflow, budget, candidates):
    require(
        isinstance(base, str)
        and all(type(i) is int for i in (issue, workflow, budget))
        and isinstance(candidates, (list, tuple))
        and all(isinstance(c, str) for c in candidates),
        "请核对基线、预算和方案格式",
    )
    api = hub.GitHub(repo)
    require(
        hub.SHA.fullmatch(base)
        and 0 < issue < 2**31
        and 0 < workflow < 2**63
        and 0 < budget < 2**63,
        "请指定 Issue、完整基线 SHA、workflow 编号和预算",
    )
    require(2 <= len(candidates) <= 5, "每次选择 2 至 5 个方案")
    rows = []
    for text in candidates:
        require(
            re.fullmatch(r"[1-9][0-9]{0,9}:[1-9][0-9]{0,17}:(?:0|[1-9][0-9]{0,17})", text),
            "请用 PR编号:运行编号:申报token数",
        )
        n, run_id, used = map(int, text.split(":"))
        require(
            n < 2**31 and n != issue and all(r[0] != n and r[1] != run_id for r in rows),
            "请核对重复或无效的 PR、运行编号",
        )
        rows.append((n, run_id, used))
    try:
        data = _snapshot(api, issue, rows)
        task = data["issue"]
        require(task and task["number"] == issue and task["id"], "请核对验收 Issue")
        criteria = hub.acceptance(task["body"])
        require(criteria, "请先在 Issue 中列出「## 验收标准」")
        results = []
        for pr, run_id, used in rows:
            proposal = data.get(f"p{pr}")
            result = {
                "pr": pr,
                "run": run_id,
                "reported_tokens": used,
                "url": f"{api.root}/pull/{pr}",
                "evidence": f"{api.root}/actions/runs/{run_id}",
            }
            if used > budget:
                state = "over-budget"
            elif not proposal or not any(
                link["id"] == task["id"] for link in proposal["closingIssuesReferences"]["nodes"]
            ):
                state = "issue-unverified"
            else:
                state = _check(api, proposal, pr, run_id, workflow, base)
            if proposal:
                result["head"] = proposal["headRefOid"]
            result["check"] = state
            results.append(result)
        # Do not publish a coherent-looking table if a PR moved during the reads.
        require(data == _snapshot(api, issue, rows), "核对期间 Issue 或 PR 已变化，请重新比较")
        return {
            "repo": repo,
            "issue": issue,
            "acceptance": criteria,
            "base": base,
            "workflow": workflow,
            "budget": budget,
            "items": results,
            "note": "仅核对工作流结果。用量为申报值，需人工核对用例与证据。",
        }
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ValidationError("GitHub 证据不完整，请核对原帖与运行记录") from None
