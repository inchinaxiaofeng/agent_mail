"""Stdlib HTTP + SQLite WAL append-only mailbox server for non-Git AgentMail transport."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import mimetypes
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, team
from .frontmatter import dump_frontmatter, parse_frontmatter
from .ids import generate_id
from .models import (
    MESSAGE_TYPES,
    PRIORITIES,
    REPLY_REQUIRED_TYPES,
    Message,
    parse_recipient_address,
    utc_now_iso,
)
from .transport import SHA256_RE, content_digest

MAX_BLOB_SIZE = 262144
MAX_MANIFEST_SIZE = 16384
MAX_WAIT_SECONDS = 30.0
STORE_ID_RE = re.compile(r"^[A-Z0-9]{26}$")
MESSAGE_PATH_RE = re.compile(r"^messages/[^/\\]+\.md$")
FENCE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
CHAT_API_VERSION = "v1"
CHAT_CAPABILITIES = [
    "mailboxes",
    "messages",
    "threads",
    "contacts",
    "events_poll",
    "events_sse",
]
VALID_CHAT_VIEWS = ("all", "inbox", "attention", "sent", "archived")
STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
SERVER_UI_PATH = STATIC_DIR / "index.html"
STATIC_MIME_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}
_SERVER_MODE_HEAD_TAG = (
    '  <script>window.AMAIL_SERVER_MODE = true; '
    'document.documentElement.classList.add("server-mode");</script>\n'
)
_SERVER_ADAPTER_SCRIPT_TAG = '  <script src="/static/server_adapter.js" defer></script>\n'


def _render_server_index() -> bytes:
    if not SERVER_UI_PATH.is_file():
        raise StoreNotFoundError("Server UI not found")
    html = SERVER_UI_PATH.read_text(encoding="utf-8")
    if "</head>" in html:
        html = html.replace("</head>", _SERVER_MODE_HEAD_TAG + "</head>", 1)
    else:
        html = _SERVER_MODE_HEAD_TAG + html
    app_tag = '<script src="/static/app.js" defer></script>'
    if app_tag in html:
        html = html.replace(app_tag, _SERVER_ADAPTER_SCRIPT_TAG + "  " + app_tag, 1)
    elif "</body>" in html:
        html = html.replace("</body>", _SERVER_ADAPTER_SCRIPT_TAG + "</body>", 1)
    else:
        html += _SERVER_ADAPTER_SCRIPT_TAG
    return html.encode("utf-8")

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
    store_id TEXT PRIMARY KEY,
    manifest_bytes BLOB NOT NULL,
    manifest_digest TEXT NOT NULL,
    head_seq INTEGER NOT NULL DEFAULT 0,
    store_generation TEXT NOT NULL DEFAULT '',
    membership_version INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs (
    store_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    content BLOB NOT NULL,
    PRIMARY KEY (store_id, digest)
);
CREATE TABLE IF NOT EXISTS events (
    store_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (store_id, seq),
    UNIQUE (store_id, path)
);
CREATE INDEX IF NOT EXISTS idx_events_store_seq ON events(store_id, seq);
CREATE TABLE IF NOT EXISTS fences (
    store_id TEXT NOT NULL,
    fence_key TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (store_id, fence_key)
);
"""


class StoreConflictError(Exception):
    def __init__(self, payload: Dict[str, Any]):
        self.payload = payload
        super().__init__(payload.get("error", "conflict"))


class StoreNotFoundError(Exception):
    pass


class StoreBadRequestError(Exception):
    pass


class MailboxDatabase:
    """Thread-safe SQLite WAL storage with per-store long-poll notification."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: List[sqlite3.Connection] = []
        self._write_lock = threading.Lock()
        self._cond_lock = threading.Lock()
        self._conditions: Dict[str, threading.Condition] = {}
        self._global_cond = threading.Condition()
        self._closed = False
        # Initialize schema and WAL mode eagerly on the main connection.
        conn = self._conn()
        conn.executescript(SCHEMA)
        self._migrate_schema(conn)

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(stores)").fetchall()
        }
        if "store_generation" not in cols:
            conn.execute("ALTER TABLE stores ADD COLUMN store_generation TEXT NOT NULL DEFAULT ''")
        if "membership_version" not in cols:
            conn.execute("ALTER TABLE stores ADD COLUMN membership_version INTEGER NOT NULL DEFAULT 0")
        rows = conn.execute(
            "SELECT store_id FROM stores WHERE store_generation = '' OR store_generation IS NULL"
        ).fetchall()
        if rows:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for r in rows:
                    conn.execute(
                        "UPDATE stores SET store_generation = ? WHERE store_id = ?",
                        (str(uuid.uuid4()), r["store_id"]),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        self._local.conn = conn
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def _condition(self, store_id: str) -> threading.Condition:
        with self._cond_lock:
            cond = self._conditions.get(store_id)
            if cond is None:
                cond = threading.Condition()
                self._conditions[store_id] = cond
            return cond

    def _notify(self, store_id: str) -> None:
        cond = self._condition(store_id)
        with cond:
            cond.notify_all()
        with self._global_cond:
            self._global_cond.notify_all()

    def close(self) -> None:
        self._closed = True
        with self._cond_lock:
            conds = list(self._conditions.values())
        for cond in conds:
            with cond:
                cond.notify_all()
        with self._global_cond:
            self._global_cond.notify_all()
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def bootstrap(self, store_id: str, manifest_bytes: bytes) -> Tuple[int, Dict[str, Any]]:
        if not STORE_ID_RE.fullmatch(store_id):
            raise StoreBadRequestError("Invalid store_id")
        if not manifest_bytes or len(manifest_bytes) > MAX_MANIFEST_SIZE:
            raise StoreBadRequestError("Invalid manifest size")
        try:
            parsed = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise StoreBadRequestError("Manifest must be valid UTF-8 JSON") from exc
        if (
            not isinstance(parsed, dict)
            or parsed.get("external") is not True
            or parsed.get("store_id") != store_id
        ):
            raise StoreBadRequestError("Manifest store_id or external flag mismatch")
        digest = content_digest(manifest_bytes, scheme="sha256")
        now = time.time()
        generation = str(uuid.uuid4())
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT manifest_digest, head_seq, store_generation, membership_version "
                    "FROM stores WHERE store_id = ?",
                    (store_id,),
                ).fetchone()
                if row is not None:
                    conn.execute("COMMIT")
                    if row["manifest_digest"] == digest:
                        return HTTPStatus.OK, {
                            "store_id": store_id,
                            "head": str(row["head_seq"]),
                            "store_generation": str(row["store_generation"]),
                            "membership_version": int(row["membership_version"]),
                            "digest": digest,
                            "status": "exists",
                        }
                    raise StoreConflictError(
                        {
                            "error": "manifest_conflict",
                            "store_id": store_id,
                            "existing_digest": row["manifest_digest"],
                            "digest": digest,
                        }
                    )
                conn.execute(
                    "INSERT INTO stores "
                    "(store_id, manifest_bytes, manifest_digest, head_seq, store_generation, membership_version, created_at) "
                    "VALUES (?, ?, ?, 0, ?, 0, ?)",
                    (store_id, manifest_bytes, digest, generation, now),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        self._notify(store_id)
        return HTTPStatus.CREATED, {
            "store_id": store_id,
            "head": "0",
            "store_generation": generation,
            "membership_version": 0,
            "digest": digest,
            "status": "created",
        }

    def get_manifest(self, store_id: str) -> Tuple[bytes, str, int, str]:
        row = self._conn().execute(
            "SELECT manifest_bytes, manifest_digest, head_seq, store_generation "
            "FROM stores WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if row is None:
            raise StoreNotFoundError("Store not found")
        return (
            bytes(row["manifest_bytes"]),
            str(row["manifest_digest"]),
            int(row["head_seq"]),
            str(row["store_generation"]),
        )

    def get_head(self, store_id: str) -> Dict[str, Any]:
        row = self._conn().execute(
            "SELECT head_seq, manifest_digest, store_generation, membership_version "
            "FROM stores WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if row is None:
            raise StoreNotFoundError("Store not found")
        return {
            "store_id": store_id,
            "head": str(row["head_seq"]),
            "store_generation": str(row["store_generation"]),
            "membership_version": int(row["membership_version"]),
            "manifest_digest": row["manifest_digest"],
        }

    def _query_events(
        self, store_id: str, since: int
    ) -> Tuple[int, str, str, int, List[Dict[str, Any]]]:
        conn = self._conn()
        store_row = conn.execute(
            "SELECT head_seq, manifest_digest, store_generation, membership_version "
            "FROM stores WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if store_row is None:
            raise StoreNotFoundError("Store not found")
        rows = conn.execute(
            "SELECT seq, path, digest, size, created_at FROM events "
            "WHERE store_id = ? AND seq > ? ORDER BY seq ASC",
            (store_id, since),
        ).fetchall()
        events = [
            {
                "seq": int(r["seq"]),
                "path": r["path"],
                "digest": r["digest"],
                "size": int(r["size"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        head_seq = max(int(store_row["head_seq"]), events[-1]["seq"] if events else 0)
        return (
            head_seq,
            str(store_row["manifest_digest"]),
            str(store_row["store_generation"]),
            int(store_row["membership_version"]),
            events,
        )

    def get_events(
        self, store_id: str, since: int = 0, wait: float = 0.0
    ) -> Dict[str, Any]:
        if since < 0:
            raise StoreBadRequestError("since must be >= 0")
        wait = max(0.0, min(float(wait), MAX_WAIT_SECONDS))
        head_seq, manifest_digest, generation, membership_ver, events = self._query_events(
            store_id, since
        )
        if not events and wait > 0.0 and not self._closed:
            deadline = time.monotonic() + wait
            cond = self._condition(store_id)
            while not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with cond:
                    head_seq, manifest_digest, generation, membership_ver, events = (
                        self._query_events(store_id, since)
                    )
                    if events or self._closed:
                        break
                    cond.wait(timeout=remaining)
                head_seq, manifest_digest, generation, membership_ver, events = (
                    self._query_events(store_id, since)
                )
                if events:
                    break
        return {
            "store_id": store_id,
            "head": str(head_seq),
            "store_generation": generation,
            "membership_version": membership_ver,
            "manifest_digest": manifest_digest,
            "events": events,
        }

    def append_message(
        self,
        store_id: str,
        path: str,
        raw: bytes,
        expected_digest: Optional[str] = None,
        *,
        expected_membership_version: Optional[int] = None,
        membership_version: Optional[int] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(path, str) or not MESSAGE_PATH_RE.fullmatch(path) or ".." in path:
            raise StoreBadRequestError("Invalid message path")
        if not raw or len(raw) > MAX_BLOB_SIZE:
            raise StoreBadRequestError("Invalid message size")
        if expected_membership_version is not None:
            if isinstance(expected_membership_version, bool) or not isinstance(
                expected_membership_version, int
            ) or expected_membership_version < 0:
                raise StoreBadRequestError("Invalid expected_membership_version")
        if membership_version is not None:
            if isinstance(membership_version, bool) or not isinstance(
                membership_version, int
            ) or membership_version < 0:
                raise StoreBadRequestError("Invalid membership_version")
        actual_digest = content_digest(raw, scheme="sha256")
        if expected_digest is not None:
            if not SHA256_RE.fullmatch(expected_digest):
                raise StoreBadRequestError("Invalid sha256 digest format")
            if expected_digest != actual_digest:
                raise StoreBadRequestError("Digest mismatch")

        now = time.time()
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store_row = conn.execute(
                    "SELECT head_seq, store_generation, membership_version "
                    "FROM stores WHERE store_id = ?",
                    (store_id,),
                ).fetchone()
                if store_row is None:
                    conn.execute("ROLLBACK")
                    raise StoreNotFoundError("Store not found")

                generation = str(store_row["store_generation"])
                current_membership = int(store_row["membership_version"])

                # Idempotent dedup check MUST precede membership_version check so
                # retries of an already-committed message succeed even after revocation.
                existing = conn.execute(
                    "SELECT seq, digest FROM events WHERE store_id = ? AND path = ?",
                    (store_id, path),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    if existing["digest"] == actual_digest:
                        return HTTPStatus.OK, {
                            "status": "duplicate",
                            "store_id": store_id,
                            "seq": int(existing["seq"]),
                            "head": str(store_row["head_seq"]),
                            "store_generation": generation,
                            "membership_version": current_membership,
                            "path": path,
                            "digest": actual_digest,
                        }
                    raise StoreConflictError(
                        {
                            "error": "conflict",
                            "store_id": store_id,
                            "path": path,
                            "existing_digest": existing["digest"],
                            "digest": actual_digest,
                        }
                    )

                if expected_membership_version is not None and current_membership != expected_membership_version:
                    conn.execute("ROLLBACK")
                    raise StoreConflictError(
                        {
                            "error": "stale_membership_version",
                            "store_id": store_id,
                            "expected_membership_version": expected_membership_version,
                            "current_membership_version": current_membership,
                        }
                    )

                next_membership = current_membership
                if membership_version is not None:
                    if membership_version <= current_membership:
                        conn.execute("ROLLBACK")
                        raise StoreConflictError(
                            {
                                "error": "stale_membership_version",
                                "store_id": store_id,
                                "membership_version": membership_version,
                                "current_membership_version": current_membership,
                            }
                        )
                    next_membership = membership_version

                new_seq = int(store_row["head_seq"]) + 1
                conn.execute(
                    "UPDATE stores SET head_seq = ?, membership_version = ? WHERE store_id = ?",
                    (new_seq, next_membership, store_id),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO blobs (store_id, digest, size, content) "
                    "VALUES (?, ?, ?, ?)",
                    (store_id, actual_digest, len(raw), raw),
                )
                conn.execute(
                    "INSERT INTO events (store_id, seq, path, digest, size, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (store_id, new_seq, path, actual_digest, len(raw), now),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        self._notify(store_id)
        return HTTPStatus.CREATED, {
            "status": "created",
            "store_id": store_id,
            "seq": new_seq,
            "head": str(new_seq),
            "store_generation": generation,
            "membership_version": next_membership,
            "path": path,
            "digest": actual_digest,
        }

    def set_membership_version(self, store_id: str, version: int) -> Tuple[int, Dict[str, Any]]:
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise StoreBadRequestError("Invalid membership version")
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT head_seq, store_generation, membership_version "
                    "FROM stores WHERE store_id = ?",
                    (store_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise StoreNotFoundError("Store not found")
                current = int(row["membership_version"])
                if version == current:
                    conn.execute("COMMIT")
                    return HTTPStatus.OK, {
                        "status": "unchanged",
                        "store_id": store_id,
                        "membership_version": current,
                        "store_generation": str(row["store_generation"]),
                    }
                if version < current:
                    conn.execute("ROLLBACK")
                    raise StoreConflictError(
                        {
                            "error": "stale_membership_version",
                            "store_id": store_id,
                            "membership_version": version,
                            "current_membership_version": current,
                        }
                    )
                conn.execute(
                    "UPDATE stores SET membership_version = ? WHERE store_id = ? AND membership_version < ?",
                    (version, store_id, version),
                )
                conn.execute("COMMIT")
                return HTTPStatus.OK, {
                    "status": "updated",
                    "store_id": store_id,
                    "membership_version": version,
                    "store_generation": str(row["store_generation"]),
                }
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def put_fence(
        self, store_id: str, key: str, epoch: int, value: Any
    ) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(key, str) or not FENCE_KEY_RE.fullmatch(key) or ".." in key:
            raise StoreBadRequestError("Invalid fence key")
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
            raise StoreBadRequestError("Invalid fence epoch")
        try:
            canonical_value = json.dumps(value, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise StoreBadRequestError("Fence value must be JSON-serializable") from exc
        if len(canonical_value.encode("utf-8")) > MAX_MANIFEST_SIZE:
            raise StoreBadRequestError("Fence value too large")

        now = time.time()
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store_row = conn.execute(
                    "SELECT 1 FROM stores WHERE store_id = ?",
                    (store_id,),
                ).fetchone()
                if store_row is None:
                    conn.execute("ROLLBACK")
                    raise StoreNotFoundError("Store not found")

                existing = conn.execute(
                    "SELECT epoch, value_json FROM fences WHERE store_id = ? AND fence_key = ?",
                    (store_id, key),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO fences (store_id, fence_key, epoch, value_json, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (store_id, key, epoch, canonical_value, now),
                    )
                    conn.execute("COMMIT")
                    return HTTPStatus.OK, {
                        "status": "updated",
                        "store_id": store_id,
                        "key": key,
                        "epoch": epoch,
                        "value": value,
                    }

                cur_epoch = int(existing["epoch"])
                cur_value_json = str(existing["value_json"])
                if cur_epoch < epoch:
                    conn.execute(
                        "UPDATE fences SET epoch = ?, value_json = ?, updated_at = ? "
                        "WHERE store_id = ? AND fence_key = ? AND epoch < ?",
                        (epoch, canonical_value, now, store_id, key, epoch),
                    )
                    conn.execute("COMMIT")
                    return HTTPStatus.OK, {
                        "status": "updated",
                        "store_id": store_id,
                        "key": key,
                        "epoch": epoch,
                        "value": value,
                    }
                if cur_epoch == epoch and cur_value_json == canonical_value:
                    conn.execute("COMMIT")
                    return HTTPStatus.OK, {
                        "status": "unchanged",
                        "store_id": store_id,
                        "key": key,
                        "epoch": epoch,
                        "value": value,
                    }
                conn.execute("ROLLBACK")
                raise StoreConflictError(
                    {
                        "error": "stale",
                        "store_id": store_id,
                        "key": key,
                        "epoch": epoch,
                        "current_epoch": cur_epoch,
                        "current_value": json.loads(cur_value_json),
                    }
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def get_fence(self, store_id: str, key: str) -> Dict[str, Any]:
        if not isinstance(key, str) or not FENCE_KEY_RE.fullmatch(key) or ".." in key:
            raise StoreBadRequestError("Invalid fence key")
        conn = self._conn()
        store_row = conn.execute(
            "SELECT 1 FROM stores WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if store_row is None:
            raise StoreNotFoundError("Store not found")
        row = conn.execute(
            "SELECT epoch, value_json, updated_at FROM fences "
            "WHERE store_id = ? AND fence_key = ?",
            (store_id, key),
        ).fetchone()
        if row is None:
            raise StoreNotFoundError("Fence not found")
        return {
            "store_id": store_id,
            "key": key,
            "epoch": int(row["epoch"]),
            "value": json.loads(row["value_json"]),
            "updated_at": row["updated_at"],
        }

    def get_blob(self, store_id: str, digest: str) -> bytes:
        if not SHA256_RE.fullmatch(digest):
            raise StoreBadRequestError("Invalid blob digest")
        row = self._conn().execute(
            "SELECT content FROM blobs WHERE store_id = ? AND digest = ?",
            (store_id, digest),
        ).fetchone()
        if row is None:
            raise StoreNotFoundError("Blob not found")
        return bytes(row["content"])

    # --- Unified Chat API (/api/v1/*) data layer ---

    def list_stores(self) -> List[Dict[str, Any]]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT s.store_id, s.manifest_bytes, s.head_seq, s.store_generation, "
            "s.membership_version, s.created_at, COUNT(e.seq) AS msg_count "
            "FROM stores s LEFT JOIN events e ON s.store_id = e.store_id "
            "GROUP BY s.store_id ORDER BY s.created_at ASC, s.store_id ASC"
        ).fetchall()
        items: List[Dict[str, Any]] = []
        for r in rows:
            sid = str(r["store_id"])
            alias = sid
            kind = "remote"
            try:
                manifest = json.loads(bytes(r["manifest_bytes"]).decode("utf-8"))
                if isinstance(manifest, dict):
                    alias = str(manifest.get("alias") or manifest.get("name") or sid)
                    if manifest.get("team"):
                        kind = "team"
            except (UnicodeDecodeError, ValueError):
                pass
            items.append(
                {
                    "id": sid,
                    "store_id": sid,
                    "alias": alias,
                    "kind": kind,
                    "head": str(r["head_seq"]),
                    "store_generation": str(r["store_generation"]),
                    "membership_version": int(r["membership_version"]),
                    "total": int(r["msg_count"]),
                    "unread": 0,
                    "attention": 0,
                    "created_at": r["created_at"],
                }
            )
        return items

    def global_head(self) -> int:
        row = self._conn().execute(
            "SELECT COALESCE(SUM(head_seq), 0) AS total_seq FROM stores"
        ).fetchone()
        return int(row["total_seq"]) if row is not None else 0

    def get_global_events(self, since: int = 0, wait: float = 0.0) -> Dict[str, Any]:
        if since < 0:
            raise StoreBadRequestError("since must be >= 0")
        wait = max(0.0, min(float(wait), MAX_WAIT_SECONDS))
        head = self.global_head()
        if head <= since and wait > 0.0 and not self._closed:
            deadline = time.monotonic() + wait
            while not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with self._global_cond:
                    head = self.global_head()
                    if head > since or self._closed:
                        break
                    self._global_cond.wait(timeout=remaining)
                head = self.global_head()
                if head > since:
                    break
        return {
            "revision": str(head),
            "head": str(head),
            "changed": head > since,
        }

    def _load_store_messages(
        self, store_id: str
    ) -> Tuple[int, List[Tuple[int, Message, Dict[str, Any]]]]:
        conn = self._conn()
        store_row = conn.execute(
            "SELECT head_seq FROM stores WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if store_row is None:
            raise StoreNotFoundError("Store not found")
        rows = conn.execute(
            "SELECT e.seq, e.path, e.digest, e.created_at, b.content "
            "FROM events e JOIN blobs b "
            "ON e.store_id = b.store_id AND e.digest = b.digest "
            "WHERE e.store_id = ? ORDER BY e.seq ASC",
            (store_id,),
        ).fetchall()
        parsed: List[Tuple[int, Message, Dict[str, Any]]] = []
        for r in rows:
            seq = int(r["seq"])
            msg, normalized = _parse_stored_message(
                seq,
                str(r["path"]),
                str(r["digest"]),
                float(r["created_at"]),
                bytes(r["content"]),
            )
            parsed.append((seq, msg, normalized))
        return int(store_row["head_seq"]), parsed

    def query_chat_messages(
        self,
        store_id: str,
        *,
        agent: Optional[str] = None,
        view: str = "all",
        after: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        clean_view = (view or "all").strip().lower()
        if clean_view not in VALID_CHAT_VIEWS:
            raise StoreBadRequestError(
                f"Invalid view {view!r}; expected one of {', '.join(VALID_CHAT_VIEWS)}"
            )
        if limit < 0:
            raise StoreBadRequestError("Query parameter 'limit' must be >= 0")

        head_seq, entries = self._load_store_messages(store_id)
        thread_counts: Dict[str, int] = {}
        replied_by: Dict[str, set[str]] = {}
        after_seq: Optional[int] = None
        for seq, msg, _ in entries:
            tid = msg.thread_id or msg.id
            thread_counts[tid] = thread_counts.get(tid, 0) + 1
            if msg.reply_to:
                replied_by.setdefault(msg.reply_to, set()).add(msg.from_agent)
            if after and msg.id == after:
                after_seq = seq

        q_lower = q.strip().lower() if q and q.strip() else None
        clean_agent = agent.strip() if agent and agent.strip() else None

        matched: List[Dict[str, Any]] = []
        total = 0
        for seq, msg, normalized in reversed(entries):
            if after:
                if after_seq is not None:
                    if seq <= after_seq:
                        continue
                elif msg.id <= after:
                    continue

            if clean_view == "inbox":
                if clean_agent and not _matches_agent(msg.to + msg.cc, clean_agent):
                    continue
            elif clean_view == "sent":
                if clean_agent and msg.from_agent != clean_agent:
                    continue
            elif clean_view == "attention":
                needs_reply = bool(msg.expects_reply or msg.type in REPLY_REQUIRED_TYPES)
                if not needs_reply:
                    continue
                if clean_agent:
                    if msg.from_agent == clean_agent:
                        continue
                    if not _matches_agent(msg.to + msg.cc, clean_agent):
                        continue
                    if clean_agent in replied_by.get(msg.id, set()):
                        continue
            elif clean_view == "archived":
                continue

            if q_lower and not _matches_query(msg, q_lower):
                continue

            total += 1
            if limit == 0 or len(matched) < limit:
                item = dict(normalized)
                item["reply_count"] = thread_counts.get(msg.thread_id or msg.id, 1)
                matched.append(item)

        next_cursor = matched[0]["id"] if matched else after
        return {
            "mailbox": store_id,
            "agent": clean_agent or "",
            "messages": matched,
            "count": len(matched),
            "total": total,
            "next_cursor": next_cursor,
            "revision": str(head_seq),
        }

    def get_chat_thread(self, store_id: str, thread_id: str) -> Dict[str, Any]:
        _head_seq, entries = self._load_store_messages(store_id)
        msgs = [
            normalized
            for _seq, msg, normalized in entries
            if (msg.thread_id or msg.id) == thread_id or msg.id == thread_id
        ]
        if not msgs:
            raise StoreNotFoundError(f"Thread not found: {thread_id}")
        return {
            "mailbox": store_id,
            "thread_id": thread_id,
            "messages": msgs,
            "count": len(msgs),
        }

    def list_chat_contacts(self, store_id: str) -> Dict[str, Any]:
        _head_seq, entries = self._load_store_messages(store_id)
        messages = [msg for _seq, msg, _ in entries]
        users: Dict[str, Any] = {}
        groups: Dict[str, Any] = {}
        owners: Dict[str, str] = {}
        for m in sorted(messages, key=lambda item: item.id):
            if team.DIRECTORY not in m.refs:
                continue
            try:
                row, kind = team.directory_entry(m, users, owners)
            except Exception:  # noqa: BLE001
                continue
            if kind == "profile":
                users[row["username"]] = row
            else:
                groups[row["name"]] = row
        contacts_map: Dict[str, Dict[str, Any]] = {}
        members: List[Dict[str, Any]] = []
        for username, row in sorted(users.items()):
            display_name = row.get("display_name", "")
            bio = row.get("bio", "")
            agents_out: List[Dict[str, Any]] = []
            for ag in row.get("agents", []):
                addr = f"{ag['name']}@{username}"
                entry = dict(
                    ag,
                    address=addr,
                    username=username,
                    display_name=display_name,
                    bio=bio,
                    source="directory",
                )
                agents_out.append(entry)
                contacts_map[addr] = entry
            members.append(
                {
                    "username": username,
                    "display_name": display_name,
                    "bio": bio,
                    "agents": agents_out,
                }
            )

        for msg in messages:
            candidates = [msg.from_agent, *msg.to, *msg.cc]
            for raw_addr in candidates:
                addr = (raw_addr or "").strip()
                if not addr or addr.startswith("#") or addr == "all@all" or addr.startswith("all@"):
                    continue
                if addr not in contacts_map:
                    contacts_map[addr] = {
                        "address": addr,
                        "source": "messages",
                    }

        return {
            "mailbox": store_id,
            "contacts": list(contacts_map.values()),
            "members": members,
            "groups": list(groups.values()),
        }

    def create_chat_message(
        self, store_id: str, data: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(data, dict):
            raise StoreBadRequestError("Expected JSON object")

        # Mode 1: pre-signed raw message blob (content_b64 or raw markdown string)
        if "content_b64" in data or "raw" in data:
            if "content_b64" in data:
                b64 = data.get("content_b64")
                if not isinstance(b64, str):
                    raise StoreBadRequestError("content_b64 must be a string")
                try:
                    raw = base64.b64decode(b64, validate=True)
                except ValueError as exc:
                    raise StoreBadRequestError("Invalid base64 content") from exc
            else:
                raw_text = data.get("raw")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    raise StoreBadRequestError("raw must be a non-empty string")
                raw = raw_text.encode("utf-8")

            path = data.get("path")
            if not path:
                fm, _ = parse_frontmatter(raw.decode("utf-8", errors="replace"))
                msg_id = str(fm.get("id") or generate_id())
                path = f"messages/{msg_id}.md"
            expected = data.get("digest")
            expected_mv = data.get("expected_membership_version", data.get("membership_seq"))
            new_mv = data.get("membership_version")
            status, res = self.append_message(
                store_id,
                path,
                raw,
                expected_digest=expected,
                expected_membership_version=expected_mv,
                membership_version=new_mv,
            )
            _msg, normalized = _parse_stored_message(
                int(res["seq"]),
                path,
                res["digest"],
                time.time(),
                raw,
            )
            return status, {
                "mailbox": store_id,
                "message": normalized,
                "seq": res["seq"],
                "head": res["head"],
                "path": path,
                "digest": res["digest"],
            }

        # Mode 2: structured JSON chat message
        sender = str(
            data.get("from_agent")
            or data.get("from")
            or data.get("agent")
            or "human"
        ).strip()
        if not sender:
            raise StoreBadRequestError("Missing sender identity")

        recipients = _normalize_str_list(data.get("to"))
        if not recipients:
            raise StoreBadRequestError("Missing 'to' recipient")
        cc = _normalize_str_list(data.get("cc"))

        body_val = data.get("body")
        if not isinstance(body_val, str) or not body_val.strip():
            raise StoreBadRequestError("Empty body")

        subject = str(data.get("subject") or "")
        msg_type = str(data.get("type") or "note").strip() or "note"
        if msg_type not in MESSAGE_TYPES:
            raise StoreBadRequestError(f"Invalid message type: {msg_type!r}")
        priority = str(data.get("priority") or "normal").strip() or "normal"
        if priority not in PRIORITIES:
            raise StoreBadRequestError(f"Invalid priority: {priority!r}")

        reply_to_raw = data.get("reply_to")
        reply_to = str(reply_to_raw).strip() if isinstance(reply_to_raw, str) and reply_to_raw.strip() else None

        thread_id = str(data.get("thread_id") or "").strip()
        if reply_to:
            _head_seq, entries = self._load_store_messages(store_id)
            parent = None
            for _seq, msg, _ in entries:
                if msg.id == reply_to:
                    parent = msg
                    break
            if parent is None:
                raise StoreNotFoundError(f"Message not found: {reply_to}")
            thread_id = parent.thread_id or parent.id
            if not subject and parent.subject:
                subject = (
                    parent.subject
                    if parent.subject.lower().startswith("re: ")
                    else f"Re: {parent.subject}"
                )

        msg_id = generate_id()
        if not thread_id:
            thread_id = msg_id

        if "expects_reply" in data and data["expects_reply"] is not None:
            if not isinstance(data["expects_reply"], bool):
                raise StoreBadRequestError("expects_reply must be a boolean")
            expects_reply = data["expects_reply"]
        else:
            expects_reply = msg_type in REPLY_REQUIRED_TYPES or msg_type == "handoff"

        refs = _normalize_str_list(data.get("refs"))
        node = str(data.get("node") or "remote")
        msg = Message(
            id=msg_id,
            type=msg_type,
            from_agent=sender,
            to=recipients,
            cc=cc,
            subject=subject,
            body=body_val,
            created_at=utc_now_iso(),
            node=node,
            thread_id=thread_id,
            reply_to=reply_to,
            priority=priority,
            expects_reply=expects_reply,
            refs=refs,
        )
        raw = dump_frontmatter(msg.to_frontmatter(), msg.body).encode("utf-8")
        path = f"messages/{msg_id}.md"
        status, res = self.append_message(store_id, path, raw)
        normalized = msg.to_dict(include_body=True)
        normalized["body_preview"] = msg.body_preview(max_chars=180)
        normalized["seq"] = int(res["seq"])
        normalized["path"] = path
        normalized["digest"] = res["digest"]
        return status, {
            "mailbox": store_id,
            "message": normalized,
            "seq": res["seq"],
            "head": res["head"],
            "path": path,
            "digest": res["digest"],
        }


def _iso_from_epoch(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _normalize_str_list(val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        cleaned = val.strip()
        return [cleaned] if cleaned else []
    if isinstance(val, list):
        out: List[str] = []
        for item in val:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out
    raise StoreBadRequestError("Expected string or list of strings")


def _parse_stored_message(
    seq: int, path: str, digest: str, created_at: float, raw: bytes
) -> Tuple[Message, Dict[str, Any]]:
    text = raw.decode("utf-8", errors="replace")
    fm, body = parse_frontmatter(text)
    if fm and (fm.get("id") or fm.get("from") or fm.get("from_agent")):
        data = dict(fm)
        if not data.get("id"):
            data["id"] = Path(path).stem
        if not data.get("created_at"):
            data["created_at"] = _iso_from_epoch(created_at)
        msg = Message.from_dict(data, body=body)
    else:
        stem = Path(path).stem
        msg = Message.from_dict(
            {
                "id": stem,
                "created_at": _iso_from_epoch(created_at),
                "thread_id": stem,
            },
            body=text,
        )
    normalized = msg.to_dict(include_body=True)
    normalized["body_preview"] = msg.body_preview(max_chars=180)
    normalized["seq"] = seq
    normalized["path"] = path
    normalized["digest"] = digest
    return msg, normalized


def _matches_agent(recipients: List[str], agent: str) -> bool:
    for r in recipients:
        if r == agent or r == "all@all":
            return True
        if "@" in agent and r == f"all@{agent.split('@', 1)[1]}":
            return True
        base, _ = parse_recipient_address(r)
        if base == agent:
            return True
    return False


def _matches_query(msg: Message, q_lower: str) -> bool:
    haystack = " ".join(
        [
            msg.id,
            msg.thread_id,
            msg.subject,
            msg.body,
            msg.from_agent,
            *msg.to,
            *msg.cc,
        ]
    ).lower()
    return q_lower in haystack


class MailboxRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        if not getattr(self.server, "quiet", True):
            super().log_message(format, *args)

    def _resolve_cors_origin(self) -> Optional[str]:
        configured = getattr(self.server, "cors_origin", None)
        if not configured:
            return None
        if configured == "*":
            return "*"
        allowed = [part.strip() for part in configured.split(",") if part.strip()]
        req_origin = (self.headers.get("Origin") or "").strip()
        if req_origin and req_origin in allowed:
            return req_origin
        if len(allowed) == 1:
            return allowed[0]
        return None

    def _write_cors_headers(self) -> None:
        origin = self._resolve_cors_origin()
        if not origin:
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Accept, X-Amail, X-AMail-Path, X-AMail-Digest",
        )
        if origin != "*":
            self.send_header("Vary", "Origin")

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str = "application/json",
        extra_headers: Optional[Dict[str, str]] = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._write_cors_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only and data:
            self.wfile.write(data)

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        *,
        extra_headers: Optional[Dict[str, str]] = None,
        head_only: bool = False,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status,
            raw,
            content_type="application/json",
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _check_auth(self) -> bool:
        expected = getattr(self.server, "auth_token", None)
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized"},
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
            return False
        supplied = header[7:]
        if not hmac.compare_digest(supplied, expected):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized"},
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
            return False
        return True

    def _read_body(self, limit: int = MAX_BLOB_SIZE * 2) -> bytes:
        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            return b""
        try:
            length = int(length_hdr)
        except ValueError:
            raise StoreBadRequestError("Invalid Content-Length") from None
        if length < 0 or length > limit:
            raise StoreBadRequestError("Request body too large")
        return self.rfile.read(length)

    def _parse_path(self) -> Tuple[List[str], Dict[str, List[str]]]:
        parsed = urlsplit(self.path)
        parts = [unquote(p) for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        return parts, query

    def _parse_store_route(
        self,
        parts: Optional[List[str]] = None,
        query: Optional[Dict[str, List[str]]] = None,
    ) -> Tuple[str, str, Optional[str], Dict[str, List[str]]]:
        if parts is None or query is None:
            parts, query = self._parse_path()
        if len(parts) < 4 or parts[0] != "v1" or parts[1] != "stores":
            raise StoreNotFoundError("Unknown route")
        store_id = parts[2]
        resource = parts[3]
        sub = "/".join(parts[4:]) if len(parts) > 4 else None
        return store_id, resource, sub, query

    def _query_str(
        self, query: Dict[str, List[str]], key: str, default: Optional[str] = None
    ) -> Optional[str]:
        vals = query.get(key)
        if not vals:
            return default
        raw = vals[0].strip()
        return raw if raw != "" else default

    def _handle_chat_api_get(
        self, parts: List[str], query: Dict[str, List[str]], *, head_only: bool = False
    ) -> None:
        # GET /api/v1/health is intentionally discoverable without authentication.
        if parts == ["api", "v1", "health"]:
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": __version__,
                    "api_version": CHAT_API_VERSION,
                    "mode": "remote_server",
                    "auth_required": bool(getattr(self.server, "auth_token", None)),
                    "capabilities": list(CHAT_CAPABILITIES),
                },
                head_only=head_only,
            )
            return

        if not self._check_auth():
            return

        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        # GET /api/v1/mailboxes
        if parts == ["api", "v1", "mailboxes"]:
            self._send_json(
                HTTPStatus.OK,
                {
                    "mailboxes": db.list_stores(),
                    "revision": str(db.global_head()),
                },
                head_only=head_only,
            )
            return

        # GET /api/v1/events
        if parts == ["api", "v1", "events"]:
            mailbox = self._query_str(query, "mailbox")
            since_raw = self._query_str(query, "since", "0") or "0"
            wait_raw = self._query_str(query, "wait", "0") or "0"
            try:
                since = int(since_raw)
                wait = float(wait_raw)
            except ValueError as exc:
                raise StoreBadRequestError("Invalid since or wait parameter") from exc
            if mailbox:
                ev = db.get_events(mailbox, since=since, wait=wait)
                payload: Dict[str, Any] = {
                    "mailbox": mailbox,
                    "revision": ev["head"],
                    "head": ev["head"],
                    "changed": len(ev["events"]) > 0,
                    "events": ev["events"],
                }
            else:
                payload = db.get_global_events(since=since, wait=wait)
            accept = self.headers.get("Accept", "")
            if "text/event-stream" in accept:
                event_data = json.dumps(payload, ensure_ascii=False)
                sse_bytes = f"event: revision\ndata: {event_data}\n\n".encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    sse_bytes,
                    content_type="text/event-stream; charset=utf-8",
                    extra_headers={"Cache-Control": "no-cache"},
                    head_only=head_only,
                )
                return
            self._send_json(HTTPStatus.OK, payload, head_only=head_only)
            return

        # /api/v1/mailboxes/<store_id>/...
        if len(parts) >= 5 and parts[:3] == ["api", "v1", "mailboxes"]:
            store_id = parts[3]
            tail = parts[4:]
            if tail == ["messages"]:
                agent = self._query_str(query, "agent")
                view = self._query_str(query, "view", "all") or "all"
                after = self._query_str(query, "after")
                q = self._query_str(query, "q")
                limit_raw = self._query_str(query, "limit", "100") or "100"
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise StoreBadRequestError("Query parameter 'limit' must be an integer") from exc
                self._send_json(
                    HTTPStatus.OK,
                    db.query_chat_messages(
                        store_id,
                        agent=agent,
                        view=view,
                        after=after,
                        q=q,
                        limit=limit,
                    ),
                    head_only=head_only,
                )
                return
            if len(tail) == 2 and tail[0] == "threads":
                thread_id = tail[1]
                self._send_json(
                    HTTPStatus.OK,
                    db.get_chat_thread(store_id, thread_id),
                    head_only=head_only,
                )
                return
            if tail == ["contacts"]:
                self._send_json(
                    HTTPStatus.OK,
                    db.list_chat_contacts(store_id),
                    head_only=head_only,
                )
                return

        raise StoreNotFoundError("API v1 endpoint not found")

    def _handle_chat_api_post(self, parts: List[str]) -> None:
        if not self._check_auth():
            return
        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        if len(parts) == 5 and parts[:3] == ["api", "v1", "mailboxes"] and parts[4] == "messages":
            store_id = parts[3]
            body = self._read_body(limit=MAX_BLOB_SIZE * 2)
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise StoreBadRequestError("Invalid JSON body") from exc
            status, payload = db.create_chat_message(store_id, data)
            self._send_json(status, payload)
            return
        raise StoreNotFoundError("API v1 endpoint not found")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self._write_cors_headers()
        self.end_headers()

    def do_HEAD(self) -> None:
        self._handle_get(head_only=True)

    def do_GET(self) -> None:
        self._handle_get(head_only=False)

    def _serve_static(self, raw_rel_path: str, *, head_only: bool = False) -> None:
        rel_unquoted = unquote(raw_rel_path)
        if "\x00" in rel_unquoted or "\\" in rel_unquoted:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden path"}, head_only=head_only)
            return
        rel_clean = rel_unquoted.lstrip("/")
        if not rel_clean:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, head_only=head_only)
            return
        segments = [p for p in rel_clean.split("/") if p != ""]
        if any(p in (".", "..") for p in segments):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden path"}, head_only=head_only)
            return
        target = (STATIC_DIR / Path(*segments)).resolve()
        try:
            common = os.path.commonpath([str(STATIC_DIR), str(target)])
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden path"}, head_only=head_only)
            return
        if common != str(STATIC_DIR) or target == STATIC_DIR:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden path"}, head_only=head_only)
            return
        if not target.is_file():
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": f"Static file not found: {rel_clean}"},
                head_only=head_only,
            )
            return
        suffix = target.suffix.lower()
        content_type = STATIC_MIME_TYPES.get(suffix)
        if not content_type:
            guessed, _enc = mimetypes.guess_type(str(target))
            content_type = guessed or "application/octet-stream"
        self._send_bytes(
            HTTPStatus.OK,
            target.read_bytes(),
            content_type=content_type,
            extra_headers={
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
            head_only=head_only,
        )

    def _handle_get(self, *, head_only: bool = False) -> None:
        raw_path = urlsplit(self.path).path
        parts, query = self._parse_path()
        try:
            if raw_path in ("/", "/index.html"):
                self._send_bytes(
                    HTTPStatus.OK,
                    _render_server_index(),
                    content_type="text/html; charset=utf-8",
                    extra_headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                    },
                    head_only=head_only,
                )
                return
            if raw_path.startswith("/static/"):
                self._serve_static(raw_path[len("/static/"):], head_only=head_only)
                return
            if len(parts) >= 2 and parts[0] == "api" and parts[1] == "v1":
                self._handle_chat_api_get(parts, query, head_only=head_only)
                return
            if not self._check_auth():
                return
            db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
            store_id, resource, sub, query = self._parse_store_route(parts, query)
            if resource == "manifest" and sub is None:
                raw, digest, head_seq, generation = db.get_manifest(store_id)
                self._send_bytes(
                    HTTPStatus.OK,
                    raw,
                    content_type="application/json",
                    extra_headers={
                        "X-AMail-Digest": digest,
                        "X-AMail-Head": str(head_seq),
                        "X-AMail-Generation": generation,
                    },
                    head_only=head_only,
                )
            elif resource == "head" and sub is None:
                self._send_json(HTTPStatus.OK, db.get_head(store_id), head_only=head_only)
            elif resource == "events" and sub is None:
                try:
                    since = int(query.get("since", ["0"])[0])
                    wait = float(query.get("wait", ["0"])[0])
                except ValueError as exc:
                    raise StoreBadRequestError("Invalid since or wait parameter") from exc
                self._send_json(
                    HTTPStatus.OK,
                    db.get_events(store_id, since=since, wait=wait),
                    head_only=head_only,
                )
            elif resource == "blobs" and sub is not None:
                raw = db.get_blob(store_id, sub)
                self._send_bytes(
                    HTTPStatus.OK,
                    raw,
                    content_type="application/octet-stream",
                    extra_headers={"X-AMail-Digest": sub},
                    head_only=head_only,
                )
            elif resource == "fences" and sub is not None:
                self._send_json(HTTPStatus.OK, db.get_fence(store_id, sub), head_only=head_only)
            else:
                raise StoreNotFoundError("Unknown route")
        except StoreNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)}, head_only=head_only)
        except StoreBadRequestError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, head_only=head_only)
        except Exception as exc:  # noqa: BLE001
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__}, head_only=head_only
            )

    def do_POST(self) -> None:
        parts, query = self._parse_path()
        try:
            if len(parts) >= 2 and parts[0] == "api" and parts[1] == "v1":
                self._handle_chat_api_post(parts)
                return
            if not self._check_auth():
                return
            db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
            store_id, resource, sub, _query = self._parse_store_route(parts, query)
            if resource == "bootstrap" and sub is None:
                body = self._read_body(limit=MAX_MANIFEST_SIZE)
                status, payload = db.bootstrap(store_id, body)
                self._send_json(status, payload)
            elif resource == "messages" and sub is None:
                body = self._read_body(limit=MAX_BLOB_SIZE * 2)
                path_hdr = self.headers.get("X-AMail-Path")
                expected_mv: Optional[int] = None
                new_mv: Optional[int] = None
                if path_hdr:
                    expected = self.headers.get("X-AMail-Digest")
                    path, raw = path_hdr, body
                else:
                    try:
                        data = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise StoreBadRequestError("Invalid JSON body") from exc
                    if not isinstance(data, dict):
                        raise StoreBadRequestError("Expected JSON object")
                    path = data.get("path")
                    expected = data.get("digest")
                    if "expected_membership_version" in data:
                        expected_mv = data["expected_membership_version"]
                    elif "membership_seq" in data:
                        expected_mv = data["membership_seq"]
                    if "membership_version" in data:
                        new_mv = data["membership_version"]
                    b64 = data.get("content_b64")
                    if not isinstance(b64, str):
                        raise StoreBadRequestError("Missing content_b64")
                    try:
                        raw = base64.b64decode(b64, validate=True)
                    except ValueError as exc:
                        raise StoreBadRequestError("Invalid base64 content") from exc
                status, payload = db.append_message(
                    store_id,
                    path,
                    raw,
                    expected_digest=expected,
                    expected_membership_version=expected_mv,
                    membership_version=new_mv,
                )
                self._send_json(status, payload)
            else:
                raise StoreNotFoundError("Unknown route")
        except StoreNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except StoreConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, exc.payload)
        except StoreBadRequestError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__})

    def do_PUT(self) -> None:
        if not self._check_auth():
            return
        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        try:
            store_id, resource, sub, _query = self._parse_store_route()
            body = self._read_body(limit=MAX_MANIFEST_SIZE * 2)
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise StoreBadRequestError("Invalid JSON body") from exc
            if not isinstance(data, dict):
                raise StoreBadRequestError("Expected JSON object")
            if resource == "fences" and sub is not None:
                if "epoch" not in data or "value" not in data:
                    raise StoreBadRequestError("Missing epoch or value")
                status, payload = db.put_fence(store_id, sub, data["epoch"], data["value"])
                self._send_json(status, payload)
            elif resource == "membership" and sub is None:
                if "version" not in data:
                    raise StoreBadRequestError("Missing version")
                status, payload = db.set_membership_version(store_id, data["version"])
                self._send_json(status, payload)
            else:
                raise StoreNotFoundError("Unknown route")
        except StoreNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except StoreConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, exc.payload)
        except StoreBadRequestError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__})


class MailboxHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256

    def __init__(
        self,
        server_address: Tuple[str, int],
        db_path: str | Path,
        *,
        token: Optional[str] = None,
        cors_origin: Optional[str] = None,
        quiet: bool = True,
    ):
        self.db = MailboxDatabase(db_path)
        self.auth_token = token or None
        self.cors_origin = (cors_origin or "").strip() or None
        self.quiet = quiet
        super().__init__(server_address, MailboxRequestHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def server_close(self) -> None:
        self.db.close()
        super().server_close()


def create_server(
    db_path: str | Path,
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    token: Optional[str] = None,
    cors_origin: Optional[str] = None,
    quiet: bool = True,
) -> MailboxHTTPServer:
    return MailboxHTTPServer(
        (host, port),
        db_path,
        token=token,
        cors_origin=cors_origin,
        quiet=quiet,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the AgentMail HTTP+SQLite WAL append-only mailbox server."
    )
    parser.add_argument("--db", required=True, help="Path to SQLite database file")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument(
        "--token",
        default=os.environ.get("AMAIL_SERVER_TOKEN", ""),
        help="Optional bearer token (default: AMAIL_SERVER_TOKEN env var)",
    )
    parser.add_argument(
        "--cors-origin",
        default=os.environ.get("AMAIL_SERVER_CORS_ORIGIN", ""),
        help="Optional CORS Allow-Origin value (default: AMAIL_SERVER_CORS_ORIGIN env var)",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable HTTP access logs")
    args = parser.parse_args(argv)
    server = create_server(
        args.db,
        host=args.host,
        port=args.port,
        token=args.token or None,
        cors_origin=args.cors_origin or None,
        quiet=not args.verbose,
    )
    print(json.dumps({"listening": server.url, "db": str(Path(args.db).resolve())}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
