"""Stdlib HTTP + SQLite WAL append-only mailbox server for non-Git AgentMail transport."""

from __future__ import annotations

import argparse
import base64
import hashlib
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

from . import __version__, channels as ch, team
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
from .platform_compat import connect_sqlite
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
    "create_mailbox",
    "messages",
    "threads",
    "channels",
    "contacts",
    "contact_notes",
    "profile",
    "mark_all_read",
    "events_poll",
    "events_sse",
]
VALID_STATE_ACTIONS = ("read", "unread", "archive", "unarchive", "ack")
ALIAS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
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
CREATE TABLE IF NOT EXISTS channels (
    store_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (store_id, name)
);
CREATE TABLE IF NOT EXISTS profiles (
    store_id TEXT NOT NULL,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (store_id, username)
);
CREATE TABLE IF NOT EXISTS contact_notes (
    store_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    address TEXT NOT NULL,
    alias TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (store_id, owner, address)
);
CREATE TABLE IF NOT EXISTS read_cursors (
    store_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    read_at REAL,
    archived_at REAL,
    acked_at REAL,
    PRIMARY KEY (store_id, agent, msg_id)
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
        conn = connect_sqlite(
            self.db_path,
            timeout=30.0,
            busy_timeout_ms=5000,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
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

    def _require_store(self, store_id: str) -> sqlite3.Row:
        row = self._conn().execute(
            "SELECT store_id, manifest_bytes, head_seq, store_generation, membership_version "
            "FROM stores WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if row is None:
            raise StoreNotFoundError("Store not found")
        return row

    def _cursor_map(self, store_id: str, agent: str) -> Dict[str, Dict[str, bool]]:
        rows = self._conn().execute(
            "SELECT msg_id, read_at, archived_at, acked_at FROM read_cursors "
            "WHERE store_id = ? AND agent = ?",
            (store_id, agent),
        ).fetchall()
        return {
            str(r["msg_id"]): {
                "read": r["read_at"] is not None,
                "archived": r["archived_at"] is not None,
                "acked": r["acked_at"] is not None,
            }
            for r in rows
        }

    def _contact_notes_map(self, store_id: str, owner: str) -> Dict[str, Dict[str, str]]:
        rows = self._conn().execute(
            "SELECT address, alias, note FROM contact_notes "
            "WHERE store_id = ? AND owner = ?",
            (store_id, owner),
        ).fetchall()
        return {
            str(r["address"]): {
                "alias": str(r["alias"] or ""),
                "note": str(r["note"] or ""),
            }
            for r in rows
        }

    def _profiles_map(self, store_id: str) -> Dict[str, Dict[str, str]]:
        rows = self._conn().execute(
            "SELECT username, display_name, bio, updated_at FROM profiles "
            "WHERE store_id = ?",
            (store_id,),
        ).fetchall()
        return {
            str(r["username"]): {
                "display_name": str(r["display_name"] or ""),
                "bio": str(r["bio"] or ""),
                "updated_at": _iso_from_epoch(float(r["updated_at"])),
            }
            for r in rows
        }

    def _extra_channels(self, store_id: str) -> List[Dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT name, description, created_by, created_at FROM channels "
            "WHERE store_id = ? ORDER BY name ASC",
            (store_id,),
        ).fetchall()
        return [
            {
                "name": str(r["name"]),
                "description": str(r["description"] or ""),
                "created_by": str(r["created_by"] or ""),
                "created_at": _iso_from_epoch(float(r["created_at"])),
            }
            for r in rows
        ]

    def _directory_state(self, entries: List[Tuple[int, Message, Dict[str, Any]]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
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
        return users, groups

    def create_mailbox(self, data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(data, dict):
            raise StoreBadRequestError("Expected JSON object")
        raw_store_id = str(data.get("store_id") or "").strip().upper()
        store_id = raw_store_id or generate_id()
        if not STORE_ID_RE.fullmatch(store_id):
            raise StoreBadRequestError("Invalid store_id (expected 26-char ULID)")
        raw_alias = str(data.get("alias") or "").strip().lower()
        if raw_alias and not ALIAS_RE.fullmatch(raw_alias):
            raise StoreBadRequestError("alias must match [a-z][a-z0-9_-]{0,39}")
        alias = raw_alias or store_id
        kind = str(data.get("kind") or "team").strip().lower()
        if kind not in ("team", "remote"):
            raise StoreBadRequestError("kind must be 'team' or 'remote'")
        description = str(data.get("description") or "").strip()
        if len(description) > 200:
            raise StoreBadRequestError("description must be <= 200 characters")
        repo_id = str(int(hashlib.sha256(store_id.encode("utf-8")).hexdigest()[:12], 16))
        manifest: Dict[str, Any] = {
            "external": True,
            "store_id": store_id,
            "alias": alias,
            "team": kind == "team",
            "addressing": team.MODE,
            "repository_id": repo_id,
        }
        if description:
            manifest["description"] = description
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        status, boot = self.bootstrap(store_id, manifest_bytes)
        mailbox = {
            "id": store_id,
            "store_id": store_id,
            "alias": alias,
            "kind": kind,
            "transport": "http-sqlite",
            "description": description,
            "repository_id": repo_id,
            "head": boot["head"],
            "store_generation": boot["store_generation"],
            "membership_version": boot["membership_version"],
            "total": 0,
            "unread": 0,
            "attention": 0,
        }
        return status, {"mailbox": mailbox, "manifest": manifest, "status": boot["status"]}

    def list_stores(self, agent: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self._conn()
        viewer = (agent or "human").strip() or "human"
        rows = conn.execute(
            "SELECT store_id, manifest_bytes, head_seq, store_generation, "
            "membership_version, created_at FROM stores "
            "ORDER BY created_at ASC, store_id ASC"
        ).fetchall()
        items: List[Dict[str, Any]] = []
        for r in rows:
            sid = str(r["store_id"])
            alias = sid
            kind = "remote"
            description = ""
            try:
                manifest = json.loads(bytes(r["manifest_bytes"]).decode("utf-8"))
                if isinstance(manifest, dict):
                    alias = str(manifest.get("alias") or manifest.get("name") or sid)
                    description = str(manifest.get("description") or "")
                    if manifest.get("team"):
                        kind = "team"
            except (UnicodeDecodeError, ValueError):
                pass
            _head, entries = self._load_store_messages(sid)
            cursors = self._cursor_map(sid, viewer)
            replied_by: Dict[str, set[str]] = {}
            for _seq, msg, _norm in entries:
                if msg.reply_to:
                    replied_by.setdefault(msg.reply_to, set()).add(msg.from_agent)
            total = 0
            unread = 0
            attention = 0
            for _seq, msg, _norm in entries:
                if team.is_system_message(msg):
                    continue
                total += 1
                st = cursors.get(msg.id) or {}
                is_archived = bool(st.get("archived"))
                is_read = bool(st.get("read"))
                if is_archived:
                    continue
                if msg.from_agent != viewer and not is_read:
                    unread += 1
                needs_reply = bool(msg.expects_reply or msg.type in REPLY_REQUIRED_TYPES)
                if (
                    needs_reply
                    and msg.from_agent != viewer
                    and viewer not in replied_by.get(msg.id, set())
                    and not st.get("acked")
                    and _matches_agent(msg.to + msg.cc, viewer)
                ):
                    attention += 1
            items.append(
                {
                    "id": sid,
                    "store_id": sid,
                    "alias": alias,
                    "kind": kind,
                    "transport": "http-sqlite",
                    "description": description,
                    "head": str(r["head_seq"]),
                    "store_generation": str(r["store_generation"]),
                    "membership_version": int(r["membership_version"]),
                    "total": total,
                    "unread": unread,
                    "attention": attention,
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
        unread: bool = False,
        channel: Optional[str] = None,
        exclude_directory: bool = False,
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

        target_channel: Optional[str] = None
        if channel and channel.strip():
            try:
                target_channel = ch.normalize_channel_name(channel)
            except Exception as exc:
                raise StoreBadRequestError(str(exc)) from exc

        head_seq, entries = self._load_store_messages(store_id)
        viewer = (agent or "").strip() or "human"
        cursors = self._cursor_map(store_id, viewer)
        thread_counts: Dict[str, int] = {}
        replied_by: Dict[str, set[str]] = {}
        thread_channels: Dict[str, Optional[str]] = {}
        after_seq: Optional[int] = None
        for seq, msg, _ in entries:
            tid = msg.thread_id or msg.id
            if not ch.is_directory_message(msg.refs):
                thread_counts[tid] = thread_counts.get(tid, 0) + 1
                if not msg.reply_to or tid not in thread_channels:
                    ch_slug = ch.message_channel(msg.to, msg.refs)
                    if not msg.reply_to:
                        thread_channels[tid] = ch_slug
                    elif tid not in thread_channels:
                        thread_channels[tid] = ch_slug
            if msg.reply_to:
                replied_by.setdefault(msg.reply_to, set()).add(msg.from_agent)
            if after and msg.id == after:
                after_seq = seq

        q_lower = q.strip().lower() if q and q.strip() else None
        clean_agent = agent.strip() if agent and agent.strip() else None

        matched: List[Dict[str, Any]] = []
        total = 0
        for seq, msg, normalized in reversed(entries):
            is_dir = team.is_system_message(msg)
            if exclude_directory and is_dir:
                continue
            if after:
                if after_seq is not None:
                    if seq <= after_seq:
                        continue
                elif msg.id <= after:
                    continue

            cur = cursors.get(msg.id) or {}
            is_read = bool(cur.get("read"))
            is_archived = bool(cur.get("archived"))
            is_acked = bool(cur.get("acked"))

            if unread and (is_read or is_dir or is_archived or msg.from_agent == viewer):
                continue

            tid = msg.thread_id or msg.id
            if target_channel is not None and thread_channels.get(tid) != target_channel:
                continue

            if clean_view == "inbox":
                if is_archived or is_dir:
                    continue
                if clean_agent and not _matches_agent(msg.to + msg.cc, clean_agent):
                    continue
            elif clean_view == "sent":
                if clean_agent and msg.from_agent != clean_agent:
                    continue
            elif clean_view == "attention":
                if is_archived or is_dir or is_acked:
                    continue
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
                if not is_archived:
                    continue

            if q_lower and not _matches_query(msg, q_lower):
                continue

            total += 1
            if limit == 0 or len(matched) < limit:
                item = dict(normalized)
                item["reply_count"] = thread_counts.get(tid, 1)
                item["read"] = is_read
                item["archived"] = is_archived
                item["acked"] = is_acked
                item["channel"] = thread_channels.get(tid)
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

    def get_chat_thread(
        self,
        store_id: str,
        thread_id: str,
        *,
        agent: Optional[str] = None,
        mark_read: bool = False,
    ) -> Dict[str, Any]:
        _head_seq, entries = self._load_store_messages(store_id)
        viewer = (agent or "").strip() or "human"
        matched_msgs = [
            (msg, normalized)
            for _seq, msg, normalized in entries
            if (msg.thread_id or msg.id) == thread_id or msg.id == thread_id
        ]
        if not matched_msgs:
            raise StoreNotFoundError(f"Thread not found: {thread_id}")
        if mark_read:
            now = time.time()
            conn = self._conn()
            with self._write_lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for msg, _norm in matched_msgs:
                        conn.execute(
                            "INSERT OR IGNORE INTO read_cursors (store_id, agent, msg_id, read_at) "
                            "VALUES (?, ?, ?, ?)",
                            (store_id, viewer, msg.id, now),
                        )
                        conn.execute(
                            "UPDATE read_cursors SET read_at = COALESCE(read_at, ?) "
                            "WHERE store_id = ? AND agent = ? AND msg_id = ?",
                            (now, store_id, viewer, msg.id),
                        )
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        cursors = self._cursor_map(store_id, viewer)
        msgs: List[Dict[str, Any]] = []
        for msg, normalized in matched_msgs:
            cur = cursors.get(msg.id) or {}
            item = dict(normalized)
            item["read"] = bool(cur.get("read"))
            item["archived"] = bool(cur.get("archived"))
            item["acked"] = bool(cur.get("acked"))
            msgs.append(item)
        root = next((m for m in matched_msgs if not m[0].reply_to), matched_msgs[0])[0]
        return {
            "mailbox": store_id,
            "thread_id": thread_id,
            "channel": ch.message_channel(root.to, root.refs),
            "messages": msgs,
            "count": len(msgs),
        }

    def update_message_state(
        self, store_id: str, agent: str, msg_id: str, action: str
    ) -> Dict[str, Any]:
        clean_action = (action or "").strip().lower()
        if clean_action not in VALID_STATE_ACTIONS:
            raise StoreBadRequestError(
                f"Invalid state action {action!r}; expected one of {', '.join(VALID_STATE_ACTIONS)}"
            )
        viewer = (agent or "").strip() or "human"
        self._require_store(store_id)
        exists = self._conn().execute(
            "SELECT 1 FROM events WHERE store_id = ? AND path = ?",
            (store_id, f"messages/{msg_id}.md"),
        ).fetchone()
        if exists is None:
            _head, entries = self._load_store_messages(store_id)
            if not any(msg.id == msg_id for _s, msg, _n in entries):
                raise StoreNotFoundError(f"Message not found: {msg_id}")
        now = time.time()
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT read_at, archived_at, acked_at FROM read_cursors "
                    "WHERE store_id = ? AND agent = ? AND msg_id = ?",
                    (store_id, viewer, msg_id),
                ).fetchone()
                read_at = row["read_at"] if row else None
                archived_at = row["archived_at"] if row else None
                acked_at = row["acked_at"] if row else None
                if clean_action == "read":
                    read_at = read_at or now
                elif clean_action == "unread":
                    read_at = None
                elif clean_action == "archive":
                    read_at = read_at or now
                    archived_at = now
                elif clean_action == "unarchive":
                    archived_at = None
                elif clean_action == "ack":
                    read_at = read_at or now
                    acked_at = now
                conn.execute(
                    "INSERT OR REPLACE INTO read_cursors (store_id, agent, msg_id, read_at, archived_at, acked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (store_id, viewer, msg_id, read_at, archived_at, acked_at),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return {
            "agent_id": viewer,
            "updated_ids": [msg_id],
            "read": read_at is not None,
            "archive": archived_at is not None,
            "ack": acked_at is not None,
            "updated_at": _iso_from_epoch(now),
        }

    def mark_all_read(self, store_id: str, agent: str) -> Dict[str, Any]:
        viewer = (agent or "").strip() or "human"
        head_seq, entries = self._load_store_messages(store_id)
        cursors = self._cursor_map(store_id, viewer)
        to_mark = [
            msg.id
            for _seq, msg, _norm in entries
            if not team.is_system_message(msg)
            and not (cursors.get(msg.id) or {}).get("read")
        ]
        if to_mark:
            now = time.time()
            conn = self._conn()
            with self._write_lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.executemany(
                        "INSERT OR IGNORE INTO read_cursors (store_id, agent, msg_id, read_at) "
                        "VALUES (?, ?, ?, ?)",
                        [(store_id, viewer, mid, now) for mid in to_mark],
                    )
                    conn.executemany(
                        "UPDATE read_cursors SET read_at = COALESCE(read_at, ?) "
                        "WHERE store_id = ? AND agent = ? AND msg_id = ?",
                        [(now, store_id, viewer, mid) for mid in to_mark],
                    )
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        return {
            "mailbox": store_id,
            "agent": viewer,
            "updated": len(to_mark),
            "updated_ids": to_mark,
            "revision": str(head_seq),
        }

    def get_profile(self, store_id: str, agent: str) -> Dict[str, Any]:
        _head, entries = self._load_store_messages(store_id)
        users, _groups = self._directory_state(entries)
        clean_agent = (agent or "human").strip() or "human"
        username = clean_agent.split("@", 1)[1] if "@" in clean_agent else clean_agent
        signed = users.get(username) or {}
        override = self._profiles_map(store_id).get(username) or {}
        return {
            "mailbox": store_id,
            "agent": clean_agent,
            "username": username,
            "display_name": override.get("display_name", signed.get("display_name", "")),
            "bio": override.get("bio", signed.get("bio", "")),
            "updated_at": override.get("updated_at", ""),
        }

    def set_profile(
        self,
        store_id: str,
        agent: str,
        *,
        display_name: Optional[str] = None,
        bio: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._require_store(store_id)
        if display_name is None and bio is None:
            raise StoreBadRequestError("Provide display_name or bio")
        clean_agent = (agent or "human").strip() or "human"
        username = clean_agent.split("@", 1)[1] if "@" in clean_agent else clean_agent
        existing = self.get_profile(store_id, clean_agent)
        try:
            clean_name = (
                existing["display_name"]
                if display_name is None
                else team._clean_profile_text(display_name, "display_name", team.MAX_DISPLAY_NAME)
            )
            clean_bio = (
                existing["bio"]
                if bio is None
                else team._clean_profile_text(bio, "bio", team.MAX_BIO)
            )
        except Exception as exc:
            raise StoreBadRequestError(str(exc)) from exc
        now = time.time()
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO profiles (store_id, username, display_name, bio, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (store_id, username, clean_name, clean_bio, now),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return {
            "mailbox": store_id,
            "agent": clean_agent,
            "username": username,
            "display_name": clean_name,
            "bio": clean_bio,
            "updated_at": _iso_from_epoch(now),
        }

    def set_contact_note(
        self,
        store_id: str,
        owner: str,
        address: str,
        *,
        alias: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        self._require_store(store_id)
        clean_owner = (owner or "human").strip() or "human"
        clean_addr = (address or "").strip()
        if not clean_addr:
            raise StoreBadRequestError("Missing contact address")
        try:
            clean_alias = team._clean_profile_text(alias, "alias", 100)
            clean_note = team._clean_profile_text(note, "note", 500)
        except Exception as exc:
            raise StoreBadRequestError(str(exc)) from exc
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not clean_alias and not clean_note:
                    conn.execute(
                        "DELETE FROM contact_notes WHERE store_id = ? AND owner = ? AND address = ?",
                        (store_id, clean_owner, clean_addr),
                    )
                    conn.execute("COMMIT")
                    return {
                        "mailbox": store_id,
                        "owner": clean_owner,
                        "address": clean_addr,
                        "alias": "",
                        "note": "",
                        "deleted": True,
                    }
                conn.execute(
                    "INSERT OR REPLACE INTO contact_notes (store_id, owner, address, alias, note, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (store_id, clean_owner, clean_addr, clean_alias, clean_note, time.time()),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return {
            "mailbox": store_id,
            "owner": clean_owner,
            "address": clean_addr,
            "alias": clean_alias,
            "note": clean_note,
            "deleted": False,
        }

    def list_channels(self, store_id: str) -> Dict[str, Any]:
        _head, entries = self._load_store_messages(store_id)
        _users, groups = self._directory_state(entries)
        normalized = [norm for _seq, _msg, norm in entries]
        extra = self._extra_channels(store_id)
        items = ch.build_channels(normalized, extra_channels=extra, groups=groups.values())
        return {"mailbox": store_id, "channels": items}

    def create_channel(
        self,
        store_id: str,
        name: str,
        *,
        description: str = "",
        created_by: str = "human",
    ) -> Tuple[int, Dict[str, Any]]:
        self._require_store(store_id)
        try:
            slug = ch.normalize_channel_name(name, allow_default=False)
        except Exception as exc:
            raise StoreBadRequestError(str(exc)) from exc
        clean_desc = str(description or "").strip()
        if len(clean_desc) > 200:
            raise StoreBadRequestError("description must be <= 200 characters")
        clean_by = str(created_by or "human").strip() or "human"
        now = time.time()
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT created_at, created_by FROM channels WHERE store_id = ? AND name = ?",
                    (store_id, slug),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO channels (store_id, name, description, created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (store_id, slug, clean_desc, clean_by, now),
                    )
                    status = HTTPStatus.CREATED
                else:
                    conn.execute(
                        "UPDATE channels SET description = ? WHERE store_id = ? AND name = ?",
                        (clean_desc, store_id, slug),
                    )
                    clean_by = str(existing["created_by"] or clean_by)
                    status = HTTPStatus.OK
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return status, {
            "mailbox": store_id,
            "channel": {
                "name": slug,
                "target": f"#{slug}",
                "kind": "channel",
                "description": clean_desc,
                "created_by": clean_by,
                "created_at": _iso_from_epoch(now),
            },
        }

    def get_channel_threads(self, store_id: str, channel_name: str) -> Dict[str, Any]:
        _head, entries = self._load_store_messages(store_id)
        normalized = [norm for _seq, _msg, norm in entries]
        try:
            slug = ch.normalize_channel_name(channel_name)
        except Exception as exc:
            raise StoreBadRequestError(str(exc)) from exc
        threads = ch.list_channel_threads(normalized, slug)
        return {"mailbox": store_id, "channel": slug, "threads": threads, "count": len(threads)}

    def list_chat_contacts(self, store_id: str, owner: str = "human") -> Dict[str, Any]:
        _head_seq, entries = self._load_store_messages(store_id)
        messages = [msg for _seq, msg, _ in entries]
        users, groups = self._directory_state(entries)
        profile_overrides = self._profiles_map(store_id)
        scope_notes = self._contact_notes_map(store_id, (owner or "human").strip() or "human")
        contacts_map: Dict[str, Dict[str, Any]] = {}
        members: List[Dict[str, Any]] = []
        seen_users = set()
        for username, row in sorted(users.items()):
            seen_users.add(username)
            override = profile_overrides.get(username) or {}
            display_name = override.get("display_name", row.get("display_name", ""))
            bio = override.get("bio", row.get("bio", ""))
            agents_out: List[Dict[str, Any]] = []
            for ag in row.get("agents", []):
                addr = f"{ag['name']}@{username}"
                note_entry = scope_notes.get(addr) or {}
                entry = dict(
                    ag,
                    address=addr,
                    username=username,
                    display_name=display_name,
                    bio=bio,
                    local_alias=note_entry.get("alias", ""),
                    local_note=note_entry.get("note", ""),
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

        for username, override in sorted(profile_overrides.items()):
            if username in seen_users:
                continue
            members.append(
                {
                    "username": username,
                    "display_name": override.get("display_name", ""),
                    "bio": override.get("bio", ""),
                    "agents": [],
                }
            )

        for msg in messages:
            candidates = [msg.from_agent, *msg.to, *msg.cc]
            for raw_addr in candidates:
                addr = (raw_addr or "").strip()
                if not addr or addr.startswith("#") or addr == "all@all" or addr.startswith("all@"):
                    continue
                if addr not in contacts_map:
                    user_part = addr.split("@", 1)[1] if "@" in addr else addr
                    override = profile_overrides.get(user_part) or {}
                    note_entry = scope_notes.get(addr) or {}
                    contacts_map[addr] = {
                        "address": addr,
                        "username": user_part,
                        "display_name": override.get("display_name", ""),
                        "bio": override.get("bio", ""),
                        "local_alias": note_entry.get("alias", ""),
                        "local_note": note_entry.get("note", ""),
                        "source": "messages",
                    }

        return {
            "mailbox": store_id,
            "contacts": list(contacts_map.values()),
            "members": members,
            "groups": list(groups.values()),
            "contact_notes": scope_notes,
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
        raw_channel = data.get("channel")
        if raw_channel is not None and str(raw_channel).strip():
            try:
                ch_slug = ch.normalize_channel_name(str(raw_channel))
            except Exception as exc:
                raise StoreBadRequestError(str(exc)) from exc
            if not recipients:
                recipients = ["all@all" if ch_slug == ch.DEFAULT_CHANNEL else f"#{ch_slug}"]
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
            if not recipients:
                parent_ch = ch.message_channel(parent.to, parent.refs)
                if parent_ch is not None and parent.to:
                    recipients = list(parent.to)
                else:
                    recipients = [parent.from_agent]
        if not recipients:
            raise StoreBadRequestError("Missing 'to' recipient")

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
                    "transport": "http-sqlite",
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
            agent = self._query_str(query, "agent")
            self._send_json(
                HTTPStatus.OK,
                {
                    "mailboxes": db.list_stores(agent=agent),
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
                unread = (self._query_str(query, "unread", "false") or "false").lower() in ("1", "true", "yes")
                channel = self._query_str(query, "channel")
                exclude_dir = (self._query_str(query, "exclude_directory", "false") or "false").lower() in ("1", "true", "yes")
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
                        unread=unread,
                        channel=channel,
                        exclude_directory=exclude_dir,
                        after=after,
                        q=q,
                        limit=limit,
                    ),
                    head_only=head_only,
                )
                return
            if len(tail) == 2 and tail[0] == "threads":
                thread_id = tail[1]
                agent = self._query_str(query, "agent")
                mark_read = (self._query_str(query, "mark_read", "false") or "false").lower() in ("1", "true", "yes")
                self._send_json(
                    HTTPStatus.OK,
                    db.get_chat_thread(store_id, thread_id, agent=agent, mark_read=mark_read),
                    head_only=head_only,
                )
                return
            if tail == ["channels"]:
                self._send_json(
                    HTTPStatus.OK,
                    db.list_channels(store_id),
                    head_only=head_only,
                )
                return
            if len(tail) == 3 and tail[0] == "channels" and tail[2] == "threads":
                self._send_json(
                    HTTPStatus.OK,
                    db.get_channel_threads(store_id, tail[1]),
                    head_only=head_only,
                )
                return
            if tail == ["profile"]:
                agent = self._query_str(query, "agent", "human") or "human"
                self._send_json(
                    HTTPStatus.OK,
                    db.get_profile(store_id, agent),
                    head_only=head_only,
                )
                return
            if tail == ["contacts"]:
                agent = self._query_str(query, "agent", "human") or "human"
                self._send_json(
                    HTTPStatus.OK,
                    db.list_chat_contacts(store_id, owner=agent),
                    head_only=head_only,
                )
                return

        raise StoreNotFoundError("API v1 endpoint not found")

    def _handle_chat_api_post(self, parts: List[str]) -> None:
        if not self._check_auth():
            return
        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        if parts == ["api", "v1", "mailboxes"]:
            body = self._read_body(limit=MAX_MANIFEST_SIZE)
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                raise StoreBadRequestError("Invalid JSON body") from exc
            status, payload = db.create_mailbox(data)
            self._send_json(status, payload)
            return
        if len(parts) >= 5 and parts[:3] == ["api", "v1", "mailboxes"]:
            store_id = parts[3]
            tail = parts[4:]
            body = self._read_body(limit=MAX_BLOB_SIZE * 2)
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                raise StoreBadRequestError("Invalid JSON body") from exc
            if not isinstance(data, dict):
                raise StoreBadRequestError("Expected JSON object")
            if tail == ["messages"]:
                status, payload = db.create_chat_message(store_id, data)
                self._send_json(status, payload)
                return
            if tail == ["channels"]:
                status, payload = db.create_channel(
                    store_id,
                    str(data.get("name") or ""),
                    description=str(data.get("description") or ""),
                    created_by=str(data.get("created_by") or data.get("agent") or "human"),
                )
                self._send_json(status, payload)
                return
            if tail == ["mark-all-read"]:
                agent = str(data.get("agent") or "human")
                self._send_json(HTTPStatus.OK, db.mark_all_read(store_id, agent))
                return
            if len(tail) == 3 and tail[0] == "messages" and tail[2] == "state":
                action = str(data.get("action") or data.get("flag") or "")
                agent = str(data.get("agent") or "human")
                cursor = db.update_message_state(store_id, agent, tail[1], action)
                self._send_json(
                    HTTPStatus.OK,
                    {"mailbox": store_id, "action": action.lower(), "cursor": cursor},
                )
                return
        raise StoreNotFoundError("API v1 endpoint not found")

    def _handle_chat_api_put(self, parts: List[str]) -> None:
        if not self._check_auth():
            return
        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        if len(parts) >= 5 and parts[:3] == ["api", "v1", "mailboxes"]:
            store_id = parts[3]
            tail = parts[4:]
            body = self._read_body(limit=MAX_MANIFEST_SIZE * 2)
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError) as exc:
                raise StoreBadRequestError("Invalid JSON body") from exc
            if not isinstance(data, dict):
                raise StoreBadRequestError("Expected JSON object")
            if tail == ["profile"]:
                agent = str(data.get("agent") or data.get("username") or "human")
                display_name = data["display_name"] if "display_name" in data else None
                bio = data["bio"] if "bio" in data else None
                self._send_json(
                    HTTPStatus.OK,
                    db.set_profile(store_id, agent, display_name=display_name, bio=bio),
                )
                return
            if len(tail) == 3 and tail[0] == "contacts" and tail[2] == "note":
                owner = str(data.get("agent") or "human")
                alias = str(data.get("alias") or "")
                note = str(data.get("note") or "")
                self._send_json(
                    HTTPStatus.OK,
                    db.set_contact_note(store_id, owner, tail[1], alias=alias, note=note),
                )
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
        parts, _query = self._parse_path()
        try:
            if len(parts) >= 2 and parts[0] == "api" and parts[1] == "v1":
                self._handle_chat_api_put(parts)
                return
            if not self._check_auth():
                return
            db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
            store_id, resource, sub, _query = self._parse_store_route(parts, _query)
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
