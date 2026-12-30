"""SQLite-backed GitHub Discussions/Issues room state and direct GitHub read/comment API."""
from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import hub, hub_access, mailboxes
from .hub import require
from .platform_compat import connect_sqlite
from .store import ValidationError

STATUSES = ("discovered", "joined", "muted")
GITHUB_URL_RE = re.compile(
    r"^https://github\.com/([a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100})/"
    r"(discussions|issues)/([1-9][0-9]*)(?:[/?#].*)?$"
)
GITHUB_REPO_URL_RE = re.compile(
    r"^https://github\.com/([a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100})(?:\.git)?/?(?:[?#].*)?$"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    repo_key TEXT NOT NULL,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,
    number INTEGER NOT NULL,
    alias TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    comment_count INTEGER NOT NULL DEFAULT 0,
    body_preview TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'discovered',
    decided_by TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    assigned_sid TEXT NOT NULL DEFAULT '',
    last_seen_key TEXT NOT NULL DEFAULT '',
    last_notified_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, kind, number)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path() -> Path:
    custom = os.getenv("AMAIL_GITHUB_ROOMS_DB", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".config/agent-mail/github_rooms.sqlite3"


@contextmanager
def _connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect_sqlite(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def parse_github_url(url: str) -> tuple[str, str, int] | None:
    if not isinstance(url, str):
        return None
    m = GITHUB_URL_RE.fullmatch(url.strip())
    if not m:
        return None
    repo, kind, num = m[1], m[2], int(m[3])
    if repo.split("/")[1] in (".", "..") or num <= 0:
        return None
    return repo, kind, num


def _repo_levels(box: dict[str, Any]) -> dict[str, str]:
    observe = bool(box.get("observe"))
    if "hub_levels" not in box:
        default = "read" if observe else "write"
        return {"issues": default, "discussions": default}
    raw = box.get("hub_levels")
    if not isinstance(raw, dict):
        return {"issues": "off", "discussions": "off"}
    return {k: str(raw.get(k, "off")) for k in hub_access.FEATURES}


def readable_kinds(box: dict[str, Any]) -> list[str]:
    levels = _repo_levels(box)
    return [k for k in ("discussions", "issues") if levels.get(k) in ("read", "write")]


def _find_team_box(repo: str) -> dict[str, Any] | None:
    target = repo.casefold()
    matches = [
        b for b in mailboxes.entries().values()
        if b.get("enabled") and not b.get("mounting") and mailboxes.team(b)
        and str(b.get("repository", "")).casefold() == target
    ]
    return matches[0] if len(matches) == 1 else None


def list_mounted_repos() -> list[dict[str, Any]]:
    counts_by_repo: dict[str, dict[str, int]] = {}
    with _connect() as conn:
        for row in conn.execute("SELECT repo_key, status, COUNT(*) AS cnt FROM rooms GROUP BY repo_key, status"):
            bucket = counts_by_repo.setdefault(row["repo_key"], {"joined": 0, "discovered": 0, "muted": 0})
            if row["status"] in bucket:
                bucket[row["status"]] = int(row["cnt"])
    repos = []
    for box in mailboxes.entries().values():
        if not (box.get("enabled") and not box.get("mounting") and mailboxes.team(box) and box.get("repository")):
            continue
        repo = box["repository"]
        observe = bool(box.get("observe"))
        levels = _repo_levels(box)
        counts = counts_by_repo.get(repo.casefold(), {"joined": 0, "discovered": 0, "muted": 0})
        repos.append({
            "alias": box["alias"],
            "repo": repo,
            "me": box["me"],
            "observe": observe,
            "can_read_discussions": levels["discussions"] in ("read", "write"),
            "can_read_issues": levels["issues"] in ("read", "write"),
            "can_write_discussions": (not observe) and levels["discussions"] == "write",
            "can_write_issues": (not observe) and levels["issues"] == "write",
            "counts": dict(counts),
        })
    return repos


def resolve_repo_or_alias(target: str) -> tuple[str, dict[str, Any] | None]:
    require(isinstance(target, str) and target.strip(), "请指定仓库 OWNER/REPO 或团队邮箱别名")
    text = target.strip()
    parsed = parse_github_url(text)
    if parsed:
        repo = parsed[0]
        box = _find_team_box(repo)
        return (box["repository"] if box else repo), box
    repo_url = GITHUB_REPO_URL_RE.fullmatch(text)
    if repo_url:
        repo = hub.repository(repo_url[1])
        box = _find_team_box(repo)
        return (box["repository"] if box else repo), box
    if "/" not in text:
        require(mailboxes.NAME.fullmatch(text), "请指定 OWNER/REPO 或已挂载的团队邮箱别名")
        box = mailboxes.get(text)
        require(mailboxes.team(box) and not box.get("mounting") and box.get("repository"), "请先完成团队邮箱挂载")
        return box["repository"], box
    repo = hub.repository(text)
    box = _find_team_box(repo)
    return (box["repository"] if box else repo), box


def _default_membership() -> dict[str, Any]:
    return {
        "status": "discovered",
        "decided_by": "",
        "reason": "",
        "assigned_sid": "",
        "last_seen_key": "",
        "last_notified_key": "",
        "decided_at": "",
        "synced_at": "",
    }


def _row_to_membership(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "status": row["status"],
        "decided_by": row["decided_by"],
        "reason": row["reason"],
        "assigned_sid": row["assigned_sid"],
        "last_seen_key": row["last_seen_key"],
        "last_notified_key": row["last_notified_key"],
        "decided_at": row["decided_at"],
        "synced_at": row["synced_at"],
    }


def upsert_items(repo: str, kind: str, items: list[dict[str, Any]], *, alias: str = "") -> None:
    repo = hub.repository(repo)
    require(kind in hub.KINDS, "请选择 Issue 或 Discussion")
    repo_key = repo.casefold()
    now = _now()
    with _connect() as conn:
        for item in items:
            number = int(item["number"])
            require(number > 0, "无效的编号")
            title = str(item.get("title") or "")
            url = str(item.get("url") or f"https://github.com/{repo}/{kind}/{number}")
            author = str(item.get("by") or item.get("author") or "")
            updated_at = str(item.get("updated") or item.get("updated_at") or "")
            comment_count = int(item.get("comment_count") or 0)
            body_preview = str(item.get("summary") or item.get("body_preview") or "")
            conn.execute(
                """
                INSERT INTO rooms (
                    repo_key, repo, kind, number, alias, title, url, author,
                    updated_at, comment_count, body_preview, status, created_at, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
                ON CONFLICT(repo_key, kind, number) DO UPDATE SET
                    repo = excluded.repo,
                    alias = CASE WHEN excluded.alias != '' THEN excluded.alias ELSE rooms.alias END,
                    title = excluded.title,
                    url = excluded.url,
                    author = excluded.author,
                    updated_at = excluded.updated_at,
                    comment_count = excluded.comment_count,
                    body_preview = excluded.body_preview,
                    synced_at = excluded.synced_at
                """,
                (
                    repo_key, repo, kind, number, alias, title, url, author,
                    updated_at, comment_count, body_preview, now, now,
                ),
            )


def get_memberships(repo: str, kind: str) -> dict[int, dict[str, Any]]:
    repo = hub.repository(repo)
    require(kind in hub.KINDS, "请选择 Issue 或 Discussion")
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ?",
            (repo.casefold(), kind),
        ).fetchall()
    return {int(row["number"]): _row_to_membership(row) for row in rows}


def get_membership(repo: str, kind: str, number: int) -> dict[str, Any]:
    repo = hub.repository(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo.casefold(), kind, number),
        ).fetchone()
    return _row_to_membership(row) if row else _default_membership()


def set_membership(
    repo: str,
    kind: str,
    number: int,
    status: str,
    *,
    decided_by: str,
    reason: str = "",
    assigned_sid: str = "",
    title: str = "",
    url: str = "",
    alias: str = "",
) -> dict[str, Any]:
    repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    require(status in STATUSES, "无效的讨论室状态")
    require(isinstance(decided_by, str) and decided_by.strip(), "必须指定决策人")
    effective_alias = alias or (box["alias"] if box else "")
    effective_url = url or f"https://github.com/{repo}/{kind}/{number}"
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO rooms (
                repo_key, repo, kind, number, alias, title, url, status,
                decided_by, reason, assigned_sid, created_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_key, kind, number) DO UPDATE SET
                repo = excluded.repo,
                alias = CASE WHEN excluded.alias != '' THEN excluded.alias ELSE rooms.alias END,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE rooms.title END,
                url = CASE WHEN excluded.url != '' THEN excluded.url ELSE rooms.url END,
                status = excluded.status,
                decided_by = excluded.decided_by,
                reason = excluded.reason,
                assigned_sid = excluded.assigned_sid,
                decided_at = excluded.decided_at
            """,
            (
                repo.casefold(), repo, kind, number, effective_alias, title, effective_url,
                status, decided_by.strip(), reason, assigned_sid, now, now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo.casefold(), kind, number),
        ).fetchone()
    return _row_to_membership(row)


def _can_comment(repo: str, kind: str, local_owner: bool = True) -> bool:
    matches = [
        b for b in mailboxes.entries().values()
        if mailboxes.team(b) and str(b.get("repository", "")).casefold() == repo.casefold()
    ]
    if not matches:
        return bool(
            os.getenv("AMAIL_HUB_REPO", "").casefold() == repo.casefold()
            and os.getenv("AMAIL_HUB_WRITE_TOKEN")
        )
    if len(matches) != 1 or not matches[0].get("enabled") or matches[0].get("mounting"):
        return False
    if not local_owner or matches[0].get("observe"):
        return False
    levels = _repo_levels(matches[0])
    return levels.get(kind) == "write"


def _format_comments(raw_comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for entry in raw_comments:
        note = {
            "author": str(entry.get("author") or entry.get("by") or "unknown"),
            "body": str(entry.get("body") if entry.get("body") is not None else entry.get("text") or ""),
            "url": str(entry.get("url") or ""),
            "created": str(entry.get("created") or entry.get("created_at") or ""),
            "updated": str(entry.get("updated") or entry.get("updated_at") or ""),
        }
        if int(entry.get("depth") or 0) > 0 and formatted:
            formatted[-1].setdefault("replies", []).append(note)
        else:
            note["replies"] = []
            formatted.append(note)
    return formatted


def list_rooms(
    repo: str,
    kind: str = "discussions",
    *,
    page: int = 1,
    cursor: str = "",
    focus: str = "",
    status: str = "all",
    api=None,
    local_owner: bool = True,
) -> dict[str, Any]:
    resolved_repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS, "请选择 Issue 或 Discussion")
    require(status in ("all", *STATUSES), "无效的状态筛选")
    client = api or hub_access.web_client(resolved_repo, kind, local_owner=local_owner)
    result = hub.browse(client.repo, kind, 0, page, cursor, focus, "", api=client)
    upsert_items(client.repo, kind, result["items"], alias=box["alias"] if box else "")
    memberships = get_memberships(client.repo, kind)
    items = []
    for item in result["items"]:
        enriched = dict(
            item,
            repo=client.repo,
            author=str(item.get("author") or item.get("by") or ""),
            comments=int(item.get("comment_count") or item.get("comments") or 0),
            membership=memberships.get(item["number"], _default_membership()),
        )
        if status == "all" or enriched["membership"]["status"] == status:
            items.append(enriched)
    return {
        "repo": client.repo,
        "kind": kind,
        "url": result["url"],
        "next": result.get("next"),
        "can_comment": _can_comment(client.repo, kind, local_owner=local_owner),
        "items": items,
    }


def get_room_detail(
    repo: str,
    kind: str,
    number: int,
    *,
    api=None,
    local_owner: bool = True,
) -> dict[str, Any]:
    resolved_repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    client = api or hub_access.web_client(resolved_repo, kind, local_owner=local_owner)
    page = hub.read_page(client, kind, number, 1, "")
    item = page["items"][0]
    upsert_items(client.repo, kind, [item], alias=box["alias"] if box else "")
    return {
        "repo": client.repo,
        "kind": kind,
        "number": number,
        "title": item.get("title", ""),
        "author": item.get("by", ""),
        "updated": item.get("updated", ""),
        "url": item.get("url", ""),
        "body": item.get("body", ""),
        "comments": _format_comments(page.get("comments", [])),
        "can_comment": _can_comment(client.repo, kind, local_owner=local_owner),
        "membership": get_membership(client.repo, kind, number),
    }


def post_comment(
    repo: str,
    kind: str,
    number: int,
    body: str,
    *,
    api=None,
    local_owner: bool = True,
    login: str | None = None,
) -> dict[str, Any]:
    resolved_repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    text = body.strip() if isinstance(body, str) else ""
    require(bool(text), "评论内容不能为空")
    require(len(text.encode()) <= 60000, "正文太长")
    client = api or hub_access.web_client(resolved_repo, kind, local_owner=local_owner, publish=True)
    actor = login or getattr(client, "login", "")
    if not actor:
        user = hub.request("user", client.token)
        require(isinstance(user, dict) and isinstance(user.get("login"), str) and user["login"], "无法识别 GitHub 登录名")
        actor = user["login"]
    plan = dict(repo=client.repo, action="comment", kind=kind, number=number, body=text)
    result = hub._publish(client, plan, actor)
    now = _now()
    with _connect() as conn:
        row = conn.execute(
            "SELECT comment_count FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (client.repo.casefold(), kind, number),
        ).fetchone()
        new_count = (int(row["comment_count"]) if row else 0) + 1
        marker = f"self:{new_count}"
        conn.execute(
            """
            INSERT INTO rooms (
                repo_key, repo, kind, number, alias, url, comment_count,
                last_seen_key, last_notified_key, created_at, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_key, kind, number) DO UPDATE SET
                comment_count = ?,
                last_seen_key = ?,
                last_notified_key = ?,
                synced_at = ?
            """,
            (
                client.repo.casefold(), client.repo, kind, number,
                box["alias"] if box else "", f"https://github.com/{client.repo}/{kind}/{number}",
                new_count, marker, marker, now, now,
                new_count, marker, marker, now,
            ),
        )
    return {"ok": True, "url": result["url"]}


def mark_notified(repo: str, kind: str, number: int, key: str) -> None:
    repo = hub.repository(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    with _connect() as conn:
        conn.execute(
            "UPDATE rooms SET last_notified_key = ?, last_seen_key = ? WHERE repo_key = ? AND kind = ? AND number = ?",
            (key, key, repo.casefold(), kind, number),
        )


def sync_repo(box: dict[str, Any], *, api_factory=None) -> dict[str, Any]:
    require(mailboxes.team(box) and not box.get("mounting") and box.get("repository"), "需要已挂载的团队邮箱")
    repo = box["repository"]
    alias = box.get("alias", "")
    newly_discovered: list[dict[str, Any]] = []
    joined_updates: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for kind in readable_kinds(box):
        try:
            client = api_factory(box, kind) if api_factory else hub_access.TeamHub(box, graphql_feature=kind)
            page = hub.browse(client.repo, kind, 0, 1, "", "", "", api=client)
        except ValidationError as exc:
            errors[kind] = str(exc)
            continue
        upsert_items(client.repo, kind, page["items"], alias=alias)
        fetched_numbers = [int(item["number"]) for item in page["items"]]
        if not fetched_numbers:
            continue
        with _connect() as conn:
            placeholders = ",".join("?" for _ in fetched_numbers)
            rows = conn.execute(
                f"SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number IN ({placeholders})",
                (client.repo.casefold(), kind, *fetched_numbers),
            ).fetchall()
        by_num = {int(r["number"]): r for r in rows}
        for num in fetched_numbers:
            row = by_num.get(num)
            if not row:
                continue
            activity_key = f"{row['comment_count']}:{row['updated_at']}"
            entry = {
                "repo": row["repo"],
                "alias": row["alias"] or alias,
                "kind": kind,
                "number": num,
                "title": row["title"],
                "url": row["url"],
                "author": row["author"],
                "updated_at": row["updated_at"],
                "comment_count": int(row["comment_count"]),
                "body_preview": row["body_preview"],
                "status": row["status"],
                "assigned_sid": row["assigned_sid"],
                "activity_key": activity_key,
            }
            if row["status"] == "discovered" and row["last_notified_key"] == "":
                newly_discovered.append(entry)
            elif row["status"] == "joined":
                if row["last_notified_key"] == f"self:{row['comment_count']}":
                    mark_notified(client.repo, kind, num, activity_key)
                elif row["last_notified_key"] != activity_key:
                    joined_updates.append(entry)
    return {
        "repo": repo,
        "alias": alias,
        "newly_discovered": newly_discovered,
        "joined_updates": joined_updates,
        "errors": errors,
    }
