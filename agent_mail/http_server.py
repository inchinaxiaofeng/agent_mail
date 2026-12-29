"""Stdlib HTTP + SQLite WAL append-only mailbox server for non-Git AgentMail transport."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from .transport import SHA256_RE, content_digest

MAX_BLOB_SIZE = 262144
MAX_MANIFEST_SIZE = 16384
MAX_WAIT_SECONDS = 30.0
STORE_ID_RE = re.compile(r"^[A-Z0-9]{26}$")
MESSAGE_PATH_RE = re.compile(r"^messages/[^/\\]+\.md$")
FENCE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")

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

    def close(self) -> None:
        self._closed = True
        with self._cond_lock:
            conds = list(self._conditions.values())
        for cond in conds:
            with cond:
                cond.notify_all()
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


class MailboxRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        if not getattr(self.server, "quiet", True):
            super().log_message(format, *args)

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str = "application/json",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, raw, content_type="application/json")

    def _check_auth(self) -> bool:
        expected = getattr(self.server, "auth_token", None)
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return False
        supplied = header[7:]
        if not hmac.compare_digest(supplied, expected):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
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

    def _parse_store_route(self) -> Tuple[str, str, Optional[str], Dict[str, List[str]]]:
        parsed = urlsplit(self.path)
        parts = [unquote(p) for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        if len(parts) < 4 or parts[0] != "v1" or parts[1] != "stores":
            raise StoreNotFoundError("Unknown route")
        store_id = parts[2]
        resource = parts[3]
        sub = "/".join(parts[4:]) if len(parts) > 4 else None
        return store_id, resource, sub, query

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        try:
            store_id, resource, sub, query = self._parse_store_route()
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
                )
            elif resource == "head" and sub is None:
                self._send_json(HTTPStatus.OK, db.get_head(store_id))
            elif resource == "events" and sub is None:
                try:
                    since = int(query.get("since", ["0"])[0])
                    wait = float(query.get("wait", ["0"])[0])
                except ValueError as exc:
                    raise StoreBadRequestError("Invalid since or wait parameter") from exc
                self._send_json(HTTPStatus.OK, db.get_events(store_id, since=since, wait=wait))
            elif resource == "blobs" and sub is not None:
                raw = db.get_blob(store_id, sub)
                self._send_bytes(
                    HTTPStatus.OK,
                    raw,
                    content_type="application/octet-stream",
                    extra_headers={"X-AMail-Digest": sub},
                )
            elif resource == "fences" and sub is not None:
                self._send_json(HTTPStatus.OK, db.get_fence(store_id, sub))
            else:
                raise StoreNotFoundError("Unknown route")
        except StoreNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except StoreBadRequestError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        db: MailboxDatabase = self.server.db  # type: ignore[attr-defined]
        try:
            store_id, resource, sub, _query = self._parse_store_route()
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
        quiet: bool = True,
    ):
        self.db = MailboxDatabase(db_path)
        self.auth_token = token or None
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
    quiet: bool = True,
) -> MailboxHTTPServer:
    return MailboxHTTPServer((host, port), db_path, token=token, quiet=quiet)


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
    parser.add_argument("--verbose", action="store_true", help="Enable HTTP access logs")
    args = parser.parse_args(argv)
    server = create_server(
        args.db,
        host=args.host,
        port=args.port,
        token=args.token or None,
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
