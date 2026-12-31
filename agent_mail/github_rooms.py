"""SQLite-backed GitHub Discussions/Issues room state, local cache, and direct GitHub read/comment API."""
from __future__ import annotations

import json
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
NOTIFY_MODES = ("default", "muted")
STALE_SECONDS = 60.0
MAX_DISPATCH_ATTEMPTS = 5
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
    latest_activity_key TEXT NOT NULL DEFAULT '',
    human_seen_key TEXT NOT NULL DEFAULT '',
    human_notified_key TEXT NOT NULL DEFAULT '',
    agent_dispatched_key TEXT NOT NULL DEFAULT '',
    notify_mode TEXT NOT NULL DEFAULT 'default',
    last_self_comment_url TEXT NOT NULL DEFAULT '',
    last_comment_author TEXT NOT NULL DEFAULT '',
    last_comment_body TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, kind, number)
);

CREATE TABLE IF NOT EXISTS room_comments_cache (
    repo_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    number INTEGER NOT NULL,
    etag TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, kind, number)
);

CREATE TABLE IF NOT EXISTS room_dispatch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    number INTEGER NOT NULL,
    activity_key TEXT NOT NULL,
    target_sid TEXT NOT NULL DEFAULT '',
    trigger_reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE (repo_key, kind, number, activity_key, target_sid)
);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("latest_activity_key", "TEXT NOT NULL DEFAULT ''"),
    ("human_seen_key", "TEXT NOT NULL DEFAULT ''"),
    ("human_notified_key", "TEXT NOT NULL DEFAULT ''"),
    ("agent_dispatched_key", "TEXT NOT NULL DEFAULT ''"),
    ("notify_mode", "TEXT NOT NULL DEFAULT 'default'"),
    ("last_self_comment_url", "TEXT NOT NULL DEFAULT ''"),
    ("last_comment_author", "TEXT NOT NULL DEFAULT ''"),
    ("last_comment_body", "TEXT NOT NULL DEFAULT ''"),
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_stale(synced_at: str) -> bool:
    parsed = _parse_iso(synced_at)
    if parsed is None:
        return True
    age = (datetime.now(timezone.utc) - parsed).total_seconds()
    return age > STALE_SECONDS


def db_path() -> Path:
    custom = os.getenv("AMAIL_GITHUB_ROOMS_DB", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".config/agent-mail/github_rooms.sqlite3"


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(rooms)").fetchall()}
    added = False
    for col, col_def in _MIGRATION_COLUMNS:
        if col not in existing:
            conn.execute(f"ALTER TABLE rooms ADD COLUMN {col} {col_def}")
            added = True
    if added:
        conn.execute(
            """
            UPDATE rooms SET
                latest_activity_key = CASE
                    WHEN latest_activity_key = '' AND (comment_count > 0 OR updated_at != '')
                    THEN CAST(comment_count AS TEXT) || ':' || updated_at
                    ELSE latest_activity_key
                END,
                human_seen_key = CASE
                    WHEN human_seen_key = '' AND last_seen_key != '' AND last_seen_key NOT LIKE 'self:%'
                    THEN last_seen_key
                    ELSE human_seen_key
                END,
                agent_dispatched_key = CASE
                    WHEN agent_dispatched_key = '' AND last_notified_key != '' AND last_notified_key NOT LIKE 'self:%'
                    THEN last_notified_key
                    ELSE agent_dispatched_key
                END
            """
        )


@contextmanager
def _connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect_sqlite(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _activity_key(comment_count: int, updated_at: str) -> str:
    return f"{int(comment_count)}:{updated_at or ''}"


def _is_unread_row(row: sqlite3.Row | dict[str, Any]) -> bool:
    status = row["status"]
    notify_mode = row["notify_mode"] or "default"
    latest = row["latest_activity_key"] or ""
    seen = row["human_seen_key"] or ""
    return status != "muted" and notify_mode != "muted" and bool(latest) and seen != latest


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


def unread_count(repo: str | None = None, kind: str | None = None) -> int:
    path = db_path()
    if not path.is_file():
        return 0
    where = [
        "status != 'muted'",
        "COALESCE(notify_mode, 'default') != 'muted'",
        "latest_activity_key != ''",
        "human_seen_key != latest_activity_key",
    ]
    params: list[Any] = []
    if repo:
        where.append("repo_key = ?")
        params.append(hub.repository(repo).casefold())
    if kind:
        require(kind in hub.KINDS, "请选择 Issue 或 Discussion")
        where.append("kind = ?")
        params.append(kind)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM rooms WHERE {' AND '.join(where)}",
            tuple(params),
        ).fetchone()
    return int(row["cnt"]) if row else 0


def list_mounted_repos() -> list[dict[str, Any]]:
    counts_by_repo: dict[str, dict[str, int]] = {}
    unread_by_repo: dict[str, int] = {}
    synced_by_repo: dict[str, str] = {}
    if db_path().is_file():
        with _connect() as conn:
            for row in conn.execute("SELECT repo_key, status, COUNT(*) AS cnt FROM rooms GROUP BY repo_key, status"):
                bucket = counts_by_repo.setdefault(row["repo_key"], {"joined": 0, "discovered": 0, "muted": 0})
                if row["status"] in bucket:
                    bucket[row["status"]] = int(row["cnt"])
            for row in conn.execute(
                """
                SELECT repo_key, COUNT(*) AS cnt
                FROM rooms
                WHERE status != 'muted'
                  AND COALESCE(notify_mode, 'default') != 'muted'
                  AND latest_activity_key != ''
                  AND human_seen_key != latest_activity_key
                GROUP BY repo_key
                """
            ):
                unread_by_repo[row["repo_key"]] = int(row["cnt"])
            for row in conn.execute("SELECT repo_key, MAX(synced_at) AS ts FROM rooms GROUP BY repo_key"):
                synced_by_repo[row["repo_key"]] = str(row["ts"] or "")
    repos = []
    for box in mailboxes.entries().values():
        if not (box.get("enabled") and not box.get("mounting") and mailboxes.team(box) and box.get("repository")):
            continue
        repo = box["repository"]
        rkey = repo.casefold()
        observe = bool(box.get("observe"))
        levels = _repo_levels(box)
        counts = counts_by_repo.get(rkey, {"joined": 0, "discovered": 0, "muted": 0})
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
            "unread": int(unread_by_repo.get(rkey, 0)),
            "synced_at": synced_by_repo.get(rkey, ""),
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
        "notify_mode": "default",
        "latest_activity_key": "",
        "human_seen_key": "",
        "human_notified_key": "",
        "agent_dispatched_key": "",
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
        "notify_mode": row["notify_mode"] or "default",
        "latest_activity_key": row["latest_activity_key"] or "",
        "human_seen_key": row["human_seen_key"] or "",
        "human_notified_key": row["human_notified_key"] or "",
        "agent_dispatched_key": row["agent_dispatched_key"] or "",
        "last_seen_key": row["last_seen_key"],
        "last_notified_key": row["last_notified_key"],
        "decided_at": row["decided_at"],
        "synced_at": row["synced_at"],
    }


def _row_to_list_item(row: sqlite3.Row) -> dict[str, Any]:
    membership = _row_to_membership(row)
    return {
        "repo": row["repo"],
        "kind": row["kind"],
        "number": int(row["number"]),
        "title": row["title"],
        "url": row["url"],
        "by": row["author"],
        "author": row["author"],
        "updated": row["updated_at"],
        "comment_count": int(row["comment_count"]),
        "comments": int(row["comment_count"]),
        "summary": row["body_preview"],
        "unread": _is_unread_row(row),
        "membership": membership,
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
            activity = _activity_key(comment_count, updated_at)
            conn.execute(
                """
                INSERT INTO rooms (
                    repo_key, repo, kind, number, alias, title, url, author,
                    updated_at, comment_count, body_preview, latest_activity_key,
                    status, created_at, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
                ON CONFLICT(repo_key, kind, number) DO UPDATE SET
                    repo = excluded.repo,
                    alias = CASE WHEN excluded.alias != '' THEN excluded.alias ELSE rooms.alias END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE rooms.title END,
                    url = CASE WHEN excluded.url != '' THEN excluded.url ELSE rooms.url END,
                    author = CASE WHEN excluded.author != '' THEN excluded.author ELSE rooms.author END,
                    updated_at = excluded.updated_at,
                    comment_count = excluded.comment_count,
                    body_preview = CASE WHEN excluded.body_preview != '' THEN excluded.body_preview ELSE rooms.body_preview END,
                    latest_activity_key = excluded.latest_activity_key,
                    synced_at = excluded.synced_at
                """,
                (
                    repo_key, repo, kind, number, alias, title, url, author,
                    updated_at, comment_count, body_preview, activity, now, now,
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
                assigned_sid = CASE WHEN excluded.assigned_sid != '' THEN excluded.assigned_sid ELSE rooms.assigned_sid END,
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


def mark_room_read(
    repo: str,
    kind: str,
    number: int,
    *,
    activity_key: str = "",
) -> dict[str, Any]:
    resolved_repo, _ = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    repo_key = resolved_repo.casefold()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        ).fetchone()
        if not row:
            return _default_membership()
        target_key = activity_key or row["latest_activity_key"] or _activity_key(row["comment_count"], row["updated_at"])
        conn.execute(
            """
            UPDATE rooms SET
                human_seen_key = ?,
                last_seen_key = ?,
                human_notified_key = CASE WHEN human_notified_key = '' THEN ? ELSE human_notified_key END
            WHERE repo_key = ? AND kind = ? AND number = ?
            """,
            (target_key, target_key, target_key, repo_key, kind, number),
        )
        updated = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        ).fetchone()
    return _row_to_membership(updated) if updated else _default_membership()


def set_room_settings(
    repo: str,
    kind: str,
    number: int,
    *,
    assigned_sid: str | None = None,
    notify_mode: str | None = None,
) -> dict[str, Any]:
    resolved_repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    if notify_mode is not None:
        require(isinstance(notify_mode, str) and notify_mode in NOTIFY_MODES, "无效的通知模式")
    if assigned_sid is not None:
        require(isinstance(assigned_sid, str) and len(assigned_sid.strip()) <= 128, "无效的会话 ID")
        assigned_sid = assigned_sid.strip()
    repo_key = resolved_repo.casefold()
    now = _now()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        ).fetchone()
        if not row:
            conn.execute(
                """
                INSERT INTO rooms (
                    repo_key, repo, kind, number, alias, url, status,
                    assigned_sid, notify_mode, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'discovered', ?, ?, ?)
                """,
                (
                    repo_key, resolved_repo, kind, number,
                    box["alias"] if box else "",
                    f"https://github.com/{resolved_repo}/{kind}/{number}",
                    assigned_sid or "",
                    notify_mode or "default",
                    now,
                ),
            )
        else:
            next_sid = row["assigned_sid"] if assigned_sid is None else assigned_sid
            next_mode = (row["notify_mode"] or "default") if notify_mode is None else notify_mode
            conn.execute(
                "UPDATE rooms SET assigned_sid = ?, notify_mode = ? WHERE repo_key = ? AND kind = ? AND number = ?",
                (next_sid, next_mode, repo_key, kind, number),
            )
        updated = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        ).fetchone()
    return _row_to_membership(updated) if updated else _default_membership()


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


def _latest_comment_info(comments: list[dict[str, Any]]) -> tuple[str, str, str]:
    """Return (url, author, body) for the chronologically last comment or nested reply."""
    if not comments:
        return "", "", ""
    last = comments[-1]
    replies = last.get("replies") or []
    target = replies[-1] if replies else last
    return (
        str(target.get("url") or ""),
        str(target.get("author") or target.get("by") or ""),
        str(target.get("body") if target.get("body") is not None else target.get("text") or ""),
    )


def _filter_items(items: list[dict[str, Any]], *, status: str, focus: str) -> list[dict[str, Any]]:
    out = items
    if status == "unread":
        out = [it for it in out if it.get("unread")]
    elif status != "all":
        out = [it for it in out if (it.get("membership") or {}).get("status") == status]
    if focus and focus.strip():
        terms = [t for t in focus.casefold().split() if t]
        if terms:
            out = [
                it for it in out
                if all(
                    t in f"{it.get('title', '')} {it.get('summary', '')} {it.get('author', '')}".casefold()
                    for t in terms
                )
            ]
    return out


def list_rooms(
    repo: str,
    kind: str = "discussions",
    *,
    page: int = 1,
    cursor: str = "",
    focus: str = "",
    status: str = "all",
    cached_only: bool = False,
    force_remote: bool = False,
    api=None,
    local_owner: bool = True,
) -> dict[str, Any]:
    resolved_repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS, "请选择 Issue 或 Discussion")
    require(status in ("all", "unread", *STATUSES), "无效的状态筛选")
    repo_key = resolved_repo.casefold()

    with _connect() as conn:
        cached_rows = conn.execute(
            "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? ORDER BY updated_at DESC, number DESC",
            (repo_key, kind),
        ).fetchall()

    use_cache = cached_only or (
        not force_remote and page == 1 and not cursor and api is None and bool(cached_rows)
    )
    next_token: Any = None
    url = f"https://github.com/{resolved_repo}/{kind}"
    from_cache = True

    if not use_cache:
        client = api or hub_access.web_client(resolved_repo, kind, local_owner=local_owner)
        resolved_repo = client.repo
        repo_key = resolved_repo.casefold()
        result = hub.browse(client.repo, kind, 0, page, cursor, focus, "", api=client)
        upsert_items(client.repo, kind, result["items"], alias=box["alias"] if box else "")
        url = result["url"]
        next_token = result.get("next")
        from_cache = False
        if page == 1 and not cursor and not focus:
            with _connect() as conn:
                cached_rows = conn.execute(
                    "SELECT * FROM rooms WHERE repo_key = ? AND kind = ? ORDER BY updated_at DESC, number DESC",
                    (repo_key, kind),
                ).fetchall()
            all_items = [_row_to_list_item(r) for r in cached_rows]
            items = _filter_items(all_items, status=status, focus="")
        else:
            memberships = get_memberships(client.repo, kind)
            raw_items = []
            for item in result["items"]:
                m = memberships.get(item["number"], _default_membership())
                raw_items.append(
                    dict(
                        item,
                        repo=client.repo,
                        author=str(item.get("author") or item.get("by") or ""),
                        comments=int(item.get("comment_count") or item.get("comments") or 0),
                        unread=(
                            m["status"] != "muted"
                            and (m.get("notify_mode") or "default") != "muted"
                            and bool(m.get("latest_activity_key"))
                            and m.get("human_seen_key") != m.get("latest_activity_key")
                        ),
                        membership=m,
                    )
                )
            items = _filter_items(raw_items, status=status, focus="")
    else:
        all_items = [_row_to_list_item(r) for r in cached_rows]
        items = _filter_items(all_items, status=status, focus=focus)

    synced_at = max((str(r["synced_at"] or "") for r in cached_rows), default="")
    kind_unread = unread_count(resolved_repo, kind)
    repo_unread = unread_count(resolved_repo)
    return {
        "repo": resolved_repo,
        "kind": kind,
        "url": url,
        "next": next_token,
        "can_comment": _can_comment(resolved_repo, kind, local_owner=local_owner),
        "items": items,
        "unread": kind_unread,
        "repo_unread": repo_unread,
        "synced_at": synced_at,
        "stale": _is_stale(synced_at),
        "from_cache": from_cache,
    }


def _read_detail_cache(repo_key: str, kind: str, number: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT etag, detail_json, fetched_at FROM room_comments_cache WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        ).fetchone()
    if not row or not row["detail_json"]:
        return None
    try:
        detail = json.loads(row["detail_json"])
    except ValueError:
        return None
    return {
        "etag": row["etag"] or "",
        "detail": detail,
        "fetched_at": row["fetched_at"] or "",
    }


def _write_detail_cache(
    repo_key: str,
    kind: str,
    number: int,
    detail: dict[str, Any],
    *,
    etag: str = "",
) -> str:
    now = _now()
    payload = json.dumps(detail, ensure_ascii=False)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO room_comments_cache (repo_key, kind, number, etag, detail_json, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_key, kind, number) DO UPDATE SET
                etag = CASE WHEN excluded.etag != '' THEN excluded.etag ELSE room_comments_cache.etag END,
                detail_json = excluded.detail_json,
                fetched_at = excluded.fetched_at
            """,
            (repo_key, kind, number, etag, payload, now),
        )
    return now


def _invalidate_detail_cache(repo_key: str, kind: str, number: int) -> None:
    with _connect() as conn:
        conn.execute(
            "DELETE FROM room_comments_cache WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        )


def _update_last_comment_meta(repo_key: str, kind: str, number: int, author: str, body: str) -> None:
    snippet = (body or "")[:2000]
    with _connect() as conn:
        conn.execute(
            "UPDATE rooms SET last_comment_author = ?, last_comment_body = ? WHERE repo_key = ? AND kind = ? AND number = ?",
            (author, snippet, repo_key, kind, number),
        )


def get_room_detail(
    repo: str,
    kind: str,
    number: int,
    *,
    api=None,
    local_owner: bool = True,
    cached_only: bool = False,
    force_refresh: bool = False,
    preview: bool = False,
) -> dict[str, Any]:
    resolved_repo, box = resolve_repo_or_alias(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    repo_key = resolved_repo.casefold()
    cached = _read_detail_cache(repo_key, kind, number)

    if cached_only:
        require(cached is not None, "暂无本地缓存")
        if not preview:
            mark_room_read(resolved_repo, kind, number)
        detail = dict(cached["detail"])
        detail["can_comment"] = _can_comment(resolved_repo, kind, local_owner=local_owner)
        detail["membership"] = get_membership(resolved_repo, kind, number)
        detail["from_cache"] = True
        detail["fetched_at"] = cached["fetched_at"]
        return detail

    client = api or hub_access.web_client(resolved_repo, kind, local_owner=local_owner)
    resolved_repo = client.repo
    repo_key = resolved_repo.casefold()

    # Conditional ETag check for REST issues when we have a cached copy
    if kind == "issues" and cached and cached["etag"] and not force_refresh and hasattr(client, "rest"):
        try:
            probe, new_etag = client.rest(f"/issues/{number}", etag=cached["etag"], return_etag=True)
        except TypeError:
            probe, new_etag = None, ""
        if probe is hub.NOT_MODIFIED:
            fetched_at = _write_detail_cache(repo_key, kind, number, cached["detail"], etag=new_etag or cached["etag"])
            if not preview:
                mark_room_read(resolved_repo, kind, number)
            detail = dict(cached["detail"])
            detail["can_comment"] = _can_comment(resolved_repo, kind, local_owner=local_owner)
            detail["membership"] = get_membership(resolved_repo, kind, number)
            detail["from_cache"] = True
            detail["not_modified"] = True
            detail["fetched_at"] = fetched_at
            return detail

    etag = ""
    if kind == "issues" and hasattr(client, "rest"):
        try:
            issue_row, etag = client.rest(f"/issues/{number}", return_etag=True)
            require(isinstance(issue_row, dict) and issue_row.get("number") == number)
            item = hub.card(client, kind, issue_row, True)
            raw_comments = []
            if issue_row.get("comments"):
                c_rows = client.rest(f"/issues/{number}/comments?per_page={hub.SIZE}&page=1")
                for r in c_rows:
                    require(r["html_url"].lower() == f"{item['url']}#issuecomment-{int(r['id'])}".lower())
                    raw_comments.append(
                        dict(
                            depth=0,
                            url=r["html_url"],
                            text=hub._text(r["body"], 650),
                            by=hub._text((r.get("user") or {}).get("login"), 60),
                        )
                    )
            page = {"items": [item], "comments": raw_comments}
        except TypeError:
            page = hub.read_page(client, kind, number, 1, "")
    else:
        page = hub.read_page(client, kind, number, 1, "")

    item = page["items"][0]
    upsert_items(client.repo, kind, [item], alias=box["alias"] if box else "")
    formatted_comments = _format_comments(page.get("comments", []))
    _, last_author, last_body = _latest_comment_info(formatted_comments)
    if last_author or last_body:
        _update_last_comment_meta(repo_key, kind, number, last_author, last_body)

    detail_core = {
        "repo": client.repo,
        "kind": kind,
        "number": number,
        "title": item.get("title", ""),
        "author": item.get("by", ""),
        "updated": item.get("updated", ""),
        "url": item.get("url", ""),
        "body": item.get("body", ""),
        "comments": formatted_comments,
    }
    fetched_at = _write_detail_cache(repo_key, kind, number, detail_core, etag=etag)
    if not preview:
        mark_room_read(client.repo, kind, number)
    return {
        **detail_core,
        "can_comment": _can_comment(client.repo, kind, local_owner=local_owner),
        "membership": get_membership(client.repo, kind, number),
        "from_cache": False,
        "fetched_at": fetched_at,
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
    repo_key = client.repo.casefold()
    comment_url = str(result.get("url") or "")
    with _connect() as conn:
        row = conn.execute(
            "SELECT comment_count FROM rooms WHERE repo_key = ? AND kind = ? AND number = ?",
            (repo_key, kind, number),
        ).fetchone()
        new_count = (int(row["comment_count"]) if row else 0) + 1
        conn.execute(
            """
            INSERT INTO rooms (
                repo_key, repo, kind, number, alias, url, comment_count,
                last_self_comment_url, last_comment_author, created_at, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_key, kind, number) DO UPDATE SET
                comment_count = ?,
                last_self_comment_url = ?,
                last_comment_author = ?,
                synced_at = ?
            """,
            (
                repo_key, client.repo, kind, number,
                box["alias"] if box else "", f"https://github.com/{client.repo}/{kind}/{number}",
                new_count, comment_url, actor, now, now,
                new_count, comment_url, actor, now,
            ),
        )
    _invalidate_detail_cache(repo_key, kind, number)
    return {"ok": True, "url": comment_url}


def mark_notified(repo: str, kind: str, number: int, key: str) -> None:
    """Legacy helper: advances both agent_dispatched_key and last_notified_key."""
    repo = hub.repository(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    with _connect() as conn:
        conn.execute(
            """
            UPDATE rooms SET
                last_notified_key = ?,
                agent_dispatched_key = ?,
                last_seen_key = ?
            WHERE repo_key = ? AND kind = ? AND number = ?
            """,
            (key, key, key, repo.casefold(), kind, number),
        )


def mark_human_notified(repo: str, kind: str, number: int, key: str) -> None:
    repo = hub.repository(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    with _connect() as conn:
        conn.execute(
            "UPDATE rooms SET human_notified_key = ? WHERE repo_key = ? AND kind = ? AND number = ?",
            (key, repo.casefold(), kind, number),
        )


def mark_agent_dispatched(repo: str, kind: str, number: int, key: str) -> None:
    repo = hub.repository(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    with _connect() as conn:
        conn.execute(
            "UPDATE rooms SET agent_dispatched_key = ?, last_notified_key = ? WHERE repo_key = ? AND kind = ? AND number = ?",
            (key, key, repo.casefold(), kind, number),
        )


def enqueue_dispatch(
    repo: str,
    kind: str,
    number: int,
    activity_key: str,
    target_sid: str,
    trigger_reason: str,
) -> int:
    repo = hub.repository(repo)
    require(kind in hub.KINDS and type(number) is int and number > 0, "无效的讨论室标识")
    repo_key = repo.casefold()
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO room_dispatch (
                repo_key, kind, number, activity_key, target_sid,
                trigger_reason, status, attempts, last_error, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, '', ?)
            ON CONFLICT(repo_key, kind, number, activity_key, target_sid) DO NOTHING
            """,
            (repo_key, kind, number, activity_key, target_sid, trigger_reason, now),
        )
        row = conn.execute(
            """
            SELECT id FROM room_dispatch
            WHERE repo_key = ? AND kind = ? AND number = ? AND activity_key = ? AND target_sid = ?
            """,
            (repo_key, kind, number, activity_key, target_sid),
        ).fetchone()
    return int(row["id"]) if row else 0


def pending_dispatches(repo: str | None = None, *, max_attempts: int = MAX_DISPATCH_ATTEMPTS) -> list[dict[str, Any]]:
    if not db_path().is_file():
        return []
    where = ["status IN ('pending', 'waiting')", "attempts < ?"]
    params: list[Any] = [int(max_attempts)]
    if repo:
        where.append("repo_key = ?")
        params.append(hub.repository(repo).casefold())
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM room_dispatch WHERE {' AND '.join(where)} ORDER BY id ASC",
            tuple(params),
        ).fetchall()
    return [dict(r) for r in rows]


def update_dispatch(
    dispatch_id: int,
    *,
    status: str,
    error: str = "",
    increment_attempts: bool = False,
) -> None:
    now = _now()
    with _connect() as conn:
        if increment_attempts:
            conn.execute(
                """
                UPDATE room_dispatch
                SET status = ?, last_error = ?, attempts = attempts + 1, updated_at = ?
                WHERE id = ?
                """,
                (status, error, now, int(dispatch_id)),
            )
        else:
            conn.execute(
                "UPDATE room_dispatch SET status = ?, last_error = ?, updated_at = ? WHERE id = ?",
                (status, error, now, int(dispatch_id)),
            )


def _clear_self_comment(repo_key: str, kind: str, number: int, *, advance_to: str = "") -> None:
    with _connect() as conn:
        if advance_to:
            conn.execute(
                """
                UPDATE rooms SET
                    last_self_comment_url = '',
                    human_seen_key = ?,
                    human_notified_key = ?,
                    agent_dispatched_key = ?,
                    last_seen_key = ?,
                    last_notified_key = ?
                WHERE repo_key = ? AND kind = ? AND number = ?
                """,
                (advance_to, advance_to, advance_to, advance_to, advance_to, repo_key, kind, number),
            )
        else:
            conn.execute(
                "UPDATE rooms SET last_self_comment_url = '' WHERE repo_key = ? AND kind = ? AND number = ?",
                (repo_key, kind, number),
            )


def sync_repo(box: dict[str, Any], *, api_factory=None) -> dict[str, Any]:
    require(mailboxes.team(box) and not box.get("mounting") and box.get("repository"), "需要已挂载的团队邮箱")
    repo = box["repository"]
    alias = box.get("alias", "")
    newly_discovered: list[dict[str, Any]] = []
    joined_updates: list[dict[str, Any]] = []
    human_unread_updates: list[dict[str, Any]] = []
    agent_candidates: list[dict[str, Any]] = []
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
        repo_key = client.repo.casefold()
        with _connect() as conn:
            placeholders = ",".join("?" for _ in fetched_numbers)
            rows = conn.execute(
                f"SELECT * FROM rooms WHERE repo_key = ? AND kind = ? AND number IN ({placeholders})",
                (repo_key, kind, *fetched_numbers),
            ).fetchall()
        by_num = {int(r["number"]): r for r in rows}

        for num in fetched_numbers:
            row = by_num.get(num)
            if not row:
                continue
            activity_key = row["latest_activity_key"] or _activity_key(row["comment_count"], row["updated_at"])
            self_url = row["last_self_comment_url"] or ""
            last_comment_author = row["last_comment_author"] or ""
            last_comment_body = row["last_comment_body"] or ""

            needs_detail = bool(self_url) or (
                row["status"] != "muted"
                and int(row["comment_count"]) > 0
                and (
                    row["human_notified_key"] != activity_key
                    or row["agent_dispatched_key"] != activity_key
                )
            )
            is_pure_self = False
            if needs_detail:
                try:
                    detail = get_room_detail(client.repo, kind, num, api=client, preview=True, force_refresh=True)
                    last_url, c_author, c_body = _latest_comment_info(detail.get("comments", []))
                    if c_author:
                        last_comment_author = c_author
                    if c_body:
                        last_comment_body = c_body
                    if self_url:
                        if last_url and last_url.casefold() == self_url.casefold():
                            is_pure_self = True
                            _clear_self_comment(repo_key, kind, num, advance_to=activity_key)
                        else:
                            _clear_self_comment(repo_key, kind, num)
                except ValidationError:
                    if self_url:
                        _clear_self_comment(repo_key, kind, num)

            if is_pure_self:
                continue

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
                "notify_mode": row["notify_mode"] or "default",
                "assigned_sid": row["assigned_sid"],
                "activity_key": activity_key,
                "last_comment_author": last_comment_author,
                "last_comment_body": last_comment_body,
            }

            if row["status"] == "discovered" and row["human_notified_key"] != activity_key:
                newly_discovered.append(entry)
            elif row["status"] == "joined" and row["human_notified_key"] != activity_key:
                joined_updates.append(entry)

            if (
                row["status"] != "muted"
                and (row["notify_mode"] or "default") != "muted"
                and row["human_notified_key"] != activity_key
            ):
                human_unread_updates.append(entry)

            if row["status"] != "muted" and row["agent_dispatched_key"] != activity_key:
                agent_candidates.append(entry)

    return {
        "repo": repo,
        "alias": alias,
        "newly_discovered": newly_discovered,
        "joined_updates": joined_updates,
        "human_unread_updates": human_unread_updates,
        "agent_candidates": agent_candidates,
        "unread": unread_count(repo),
        "errors": errors,
    }
