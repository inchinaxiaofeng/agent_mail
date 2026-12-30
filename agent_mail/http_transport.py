"""Stdlib HTTP+SQLite transport implementing MailboxTransport."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

from . import team as directory
from .mailboxes import ID, require, team
from .store import ValidationError
from .transport import (
    RemoteBlob,
    SHA256_RE,
    content_digest,
    verify_digest,
)

META = ".agent_mail.json"
MAX_BLOB_SIZE = 262144
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_http_token(token_arg: Optional[str]) -> Dict[str, str]:
    """Resolve a CLI --token value into either an env var ref (auth_ref) or inline token."""
    if not token_arg:
        return {}
    if token_arg.startswith("env:"):
        ref = token_arg[4:]
        require(bool(_ENV_NAME_RE.fullmatch(ref)), "Invalid token env reference")
        return {"auth_ref": ref}
    if _ENV_NAME_RE.fullmatch(token_arg) and token_arg in os.environ:
        return {"auth_ref": token_arg}
    return {"token": token_arg}


class HttpSqliteTransport:
    """Append-only HTTP+SQLite WAL transport using stdlib http.client with keep-alive."""

    digest_scheme = "sha256"
    supports_incremental = True
    supports_fast_push = True

    def __init__(self, box: Dict[str, Any], store: Any, *, timeout: float = 15.0):
        self.box = box
        self.store = store
        self.timeout = timeout
        cfg = box.get("transport") or {}
        endpoint = cfg.get("endpoint", "")
        require(
            isinstance(endpoint, str)
            and (endpoint.startswith("http://") or endpoint.startswith("https://")),
            "Invalid HTTP transport endpoint",
        )
        parsed = urlsplit(endpoint.rstrip("/"))
        require(bool(parsed.hostname), "Invalid HTTP transport host")
        self.endpoint = endpoint.rstrip("/")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._auth_ref = cfg.get("auth_ref")
        self._inline_token = cfg.get("token")
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: List[http.client.HTTPConnection] = []
        self.quarantine_dir: Path = store.tmp_dir / "quarantine"
        self.last_generation: str = ""
        self.last_delta_paths: Optional[Dict[str, str]] = None

    @classmethod
    def discover(
        cls,
        endpoint: str,
        store_id: str,
        *,
        token: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        """Read an existing HTTP+SQLite store manifest without creating local state."""
        require(
            isinstance(endpoint, str)
            and (endpoint.startswith("http://") or endpoint.startswith("https://")),
            "Expected an http:// or https:// endpoint",
        )
        require(
            isinstance(store_id, str) and bool(ID.fullmatch(store_id)),
            "Invalid store ID",
        )
        clean_endpoint = endpoint.rstrip("/")
        cfg: Dict[str, Any] = {
            "kind": "http-sqlite",
            "endpoint": clean_endpoint,
            **parse_http_token(token),
        }
        dummy_store = SimpleNamespace(tmp_dir=Path(tempfile.gettempdir()))
        transport = cls({"store_id": store_id, "transport": cfg}, dummy_store, timeout=timeout)
        try:
            status, headers, raw = transport._request(
                "GET", transport._store_prefix() + "/manifest"
            )
        finally:
            transport.close()
        require(status == 200, f"Remote mailbox not found ({status})")
        require(len(raw) < 16384, "Oversize mailbox manifest")
        digest = content_digest(raw, scheme="sha256")
        hdr_digest = headers.get("x-amail-digest")
        if hdr_digest:
            require(hdr_digest == digest, "Manifest digest mismatch")
        manifest = json.loads(raw.decode("utf-8"))
        require(
            isinstance(manifest, dict)
            and manifest.get("external") is True
            and manifest.get("addressing") in directory.MODES
            and str(manifest.get("repository_id", "")).isdigit()
            and manifest.get("store_id") == store_id,
            "Not a team mailbox store",
        )
        return {
            "transport": "http-sqlite",
            "endpoint": clean_endpoint,
            "store_id": store_id,
            "repository": f"http-sqlite/{store_id.lower()}",
            "repository_id": str(manifest["repository_id"]),
            "addressing": manifest["addressing"],
            "head": headers.get("x-amail-head", "0"),
            "store_generation": headers.get("x-amail-generation", ""),
            "manifest": manifest,
        }

    def _auth_headers(self) -> Dict[str, str]:
        token = None
        if isinstance(self._auth_ref, str) and self._auth_ref:
            token = os.environ.get(self._auth_ref)
        elif isinstance(self._inline_token, str) and self._inline_token:
            token = self._inline_token
        headers = {"User-Agent": "agent-mail", "Connection": "keep-alive"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _get_conn(self, timeout: Optional[float] = None) -> http.client.HTTPConnection:
        eff_timeout = self.timeout if timeout is None else timeout
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.timeout = eff_timeout
            if conn.sock is not None:
                conn.sock.settimeout(eff_timeout)
            return conn
        if self._scheme == "https":
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=eff_timeout)
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=eff_timeout)
        self._local.conn = conn
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def _drop_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
            self._local.conn = None
            with self._conns_lock:
                if conn in self._conns:
                    self._conns.remove(conn)

    def close(self) -> None:
        self._drop_conn()
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _request(
        self,
        method: str,
        rel_path: str,
        *,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        full_path = self._base_path + rel_path
        headers = self._auth_headers()
        if content_type:
            headers["Content-Type"] = content_type
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            conn = self._get_conn(timeout=timeout)
            try:
                conn.request(method, full_path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                if resp_headers.get("connection", "").lower() == "close":
                    self._drop_conn()
                return resp.status, resp_headers, data
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                BrokenPipeError,
                ConnectionResetError,
            ) as exc:
                self._drop_conn()
                last_exc = exc
                if attempt == 0:
                    continue
                raise ValidationError(f"HTTP transport error: {exc}") from None
            except (OSError, http.client.HTTPException) as exc:
                self._drop_conn()
                raise ValidationError(f"HTTP transport error: {exc}") from None
        raise ValidationError(f"HTTP transport error: {last_exc}")

    def _store_prefix(self) -> str:
        return "/v1/stores/" + quote(self.box["store_id"], safe="")

    def retry_at(self) -> float:
        return 0.0

    def check_backoff(self) -> float:
        return 0.0

    def check_access(self) -> None:
        return None

    def prepare_local(self) -> None:
        require(not self.quarantine_dir.is_symlink(), "Unsafe quarantine cache")

    def _record_generation(self, payload: Dict[str, Any]) -> str:
        gen = payload.get("store_generation", "")
        if gen:
            require(isinstance(gen, str), "Invalid store generation")
            if self.last_generation and self.last_generation != gen:
                raise ValidationError("Remote store generation changed")
            self.last_generation = gen
        return self.last_generation

    def check_head(self) -> str:
        status, _, data = self._request("GET", self._store_prefix() + "/head")
        require(status == 200, f"Remote head check failed ({status})")
        payload = json.loads(data.decode("utf-8"))
        self._record_generation(payload)
        head = str(payload["head"])
        require(head.isdigit(), "Invalid remote head")
        return head

    def fetch_head(self, *, allow_empty: bool = False) -> str:
        status, _, data = self._request("GET", self._store_prefix() + "/head")
        if status == 404 and allow_empty:
            return ""
        require(status == 200, f"Remote head fetch failed ({status})")
        payload = json.loads(data.decode("utf-8"))
        self._record_generation(payload)
        head = str(payload["head"])
        require(head.isdigit(), "Invalid remote head")
        return head

    def verify_ancestor(self, prev_head: str, current_head: str) -> None:
        require(
            isinstance(prev_head, str)
            and isinstance(current_head, str)
            and prev_head.isdigit()
            and current_head.isdigit()
            and int(prev_head) <= int(current_head),
            "Remote history lost or rewound",
        )

    def bootstrap(self, manifest_raw: bytes) -> str:
        expected = content_digest(manifest_raw, scheme="sha256")
        status, _, data = self._request(
            "POST",
            self._store_prefix() + "/bootstrap",
            body=manifest_raw,
            content_type="application/json",
        )
        require(status in (200, 201), f"Remote bootstrap failed ({status})")
        payload = json.loads(data.decode("utf-8"))
        require(payload.get("digest") == expected, "Bootstrap manifest digest mismatch")
        self._record_generation(payload)
        head = str(payload["head"])
        require(head.isdigit(), "Invalid bootstrap head")
        return head

    def _validate_manifest(self) -> str:
        status, headers, raw = self._request("GET", self._store_prefix() + "/manifest")
        require(status == 200, f"Missing mailbox manifest ({status})")
        digest = content_digest(raw, scheme="sha256")
        hdr_digest = headers.get("x-amail-digest")
        if hdr_digest:
            require(hdr_digest == digest, "Manifest digest mismatch")
        meta = json.loads(raw.decode("utf-8"))
        require(
            meta.get("external") is True
            and meta.get("addressing")
            in (directory.MODES if team(self.box) else (None,))
            and meta.get("store_id") == self.box["store_id"]
            and meta.get("repository_id") == self.box["repository_id"],
            "Wrong remote mailbox",
        )
        return digest

    def fetch_snapshot(
        self,
        head: str,
        *,
        prev_head: str = "",
        prev_files: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, Dict[str, str]]:
        self.last_delta_paths = None
        if not head:
            return "", {}
        incremental = bool(prev_head and prev_head.isdigit() and prev_files and META in prev_files)
        since = int(prev_head) if incremental else 0
        status, _, data = self._request(
            "GET", f"{self._store_prefix()}/events?since={since}&wait=0"
        )
        require(status == 200, f"Failed to fetch events ({status})")
        payload = json.loads(data.decode("utf-8"))
        self._record_generation(payload)
        manifest_digest = payload.get("manifest_digest", "")
        require(SHA256_RE.fullmatch(manifest_digest), "Invalid manifest digest")

        if incremental and prev_files and prev_files.get(META) == manifest_digest:
            files = dict(prev_files)
        else:
            verified_manifest = self._validate_manifest()
            require(verified_manifest == manifest_digest, "Manifest changed")
            if prev_files and META in prev_files:
                require(prev_files[META] == verified_manifest, "Published data changed or removed")
            files = dict(prev_files) if incremental and prev_files else {META: verified_manifest}

        delta: Dict[str, str] = {}
        for ev in payload.get("events", []):
            path = ev.get("path", "")
            digest = ev.get("digest", "")
            size = int(ev.get("size", 0))
            require(
                isinstance(path, str)
                and path.startswith("messages/")
                and path.count("/") == 1
                and path.endswith(".md")
                and 0 < size <= MAX_BLOB_SIZE
                and bool(SHA256_RE.fullmatch(digest)),
                "Unsupported external file",
            )
            if path in files:
                require(files[path] == digest, "Published data changed or removed")
            else:
                delta[path] = digest
            files[path] = digest

        latest_head = str(payload.get("head", head))
        require(latest_head.isdigit(), "Invalid snapshot head")
        if incremental:
            self.last_delta_paths = delta
        return latest_head, files

    def fetch_blob(self, path: str, expected_digest: str) -> bytes:
        require(bool(SHA256_RE.fullmatch(expected_digest)), "Invalid blob digest")
        status, _, raw = self._request(
            "GET", self._store_prefix() + "/blobs/" + quote(expected_digest, safe="")
        )
        require(status == 200, f"Failed to fetch blob ({status})")
        require(len(raw) <= MAX_BLOB_SIZE, "Oversize message")
        require(verify_digest(raw, expected_digest), "Blob digest mismatch")
        return raw

    def _quarantine_path(self, expected_digest: str) -> Path:
        safe = expected_digest.replace(":", "_")
        return self.quarantine_dir / (safe + ".blob")

    def cache_quarantined(self, path: str, expected_digest: str, raw: bytes) -> None:
        require(verify_digest(raw, expected_digest), "Quarantine digest mismatch")
        require(not self.quarantine_dir.is_symlink(), "Unsafe quarantine cache")
        self.quarantine_dir.mkdir(mode=0o700, exist_ok=True)
        dest = self._quarantine_path(expected_digest)
        if not dest.exists():
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, dest)

    def fetch_quarantined(self, path: str, expected_digest: str) -> bytes:
        require(bool(SHA256_RE.fullmatch(expected_digest)), "Invalid quarantine digest")
        cached = self._quarantine_path(expected_digest)
        if cached.is_file() and not cached.is_symlink():
            raw = cached.read_bytes()
            if verify_digest(raw, expected_digest):
                return raw
        return self.fetch_blob(path, expected_digest)

    def append(
        self,
        base_head: str,
        files_to_add: Dict[str, bytes],
        *,
        expected_membership_version: Optional[int] = None,
        membership_version: Optional[int] = None,
    ) -> Tuple[str, Dict[str, str]]:
        contiguous_head = int(base_head) if base_head and base_head.isdigit() else 0
        has_gap = False
        added: Dict[str, str] = {}
        for path, raw in files_to_add.items():
            digest = content_digest(raw, scheme="sha256")
            body_obj: Dict[str, Any] = {
                "path": path,
                "digest": digest,
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }
            if expected_membership_version is not None:
                body_obj["expected_membership_version"] = expected_membership_version
            if membership_version is not None:
                body_obj["membership_version"] = membership_version
            payload = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")
            status, _, data = self._request(
                "POST",
                self._store_prefix() + "/messages",
                body=payload,
                content_type="application/json",
            )
            if status == 409:
                try:
                    err = json.loads(data.decode("utf-8")).get("error", "conflict")
                except (UnicodeDecodeError, ValueError):
                    err = "conflict"
                raise ValidationError(f"Published data conflict ({err}) for {path}")
            require(status in (200, 201), f"Remote append failed ({status})")
            resp = json.loads(data.decode("utf-8"))
            self._record_generation(resp)
            require(resp.get("digest") == digest, "Unverified push")
            seq = int(resp["seq"])
            if not has_gap and seq == contiguous_head + 1:
                contiguous_head = seq
            else:
                has_gap = True
            added[path] = digest
        return str(contiguous_head), added

    def set_membership_version(self, version: int) -> Dict[str, Any]:
        payload = json.dumps({"version": version}, separators=(",", ":")).encode("utf-8")
        status, _, data = self._request(
            "PUT",
            self._store_prefix() + "/membership",
            body=payload,
            content_type="application/json",
        )
        if status == 409:
            raise ValidationError("Stale membership version")
        require(status == 200, f"Membership version update failed ({status})")
        resp = json.loads(data.decode("utf-8"))
        self._record_generation(resp)
        return resp

    def put_fence(self, key: str, epoch: int, value: Any) -> Tuple[bool, Dict[str, Any]]:
        payload = json.dumps(
            {"epoch": epoch, "value": value}, separators=(",", ":")
        ).encode("utf-8")
        status, _, data = self._request(
            "PUT",
            self._store_prefix() + "/fences/" + quote(key, safe="/"),
            body=payload,
            content_type="application/json",
        )
        if status == 409:
            return False, json.loads(data.decode("utf-8"))
        require(status in (200, 201), f"Fence update failed ({status})")
        return True, json.loads(data.decode("utf-8"))

    def get_fence(self, key: str) -> Optional[Dict[str, Any]]:
        status, _, data = self._request(
            "GET",
            self._store_prefix() + "/fences/" + quote(key, safe="/"),
        )
        if status == 404:
            return None
        require(status == 200, f"Fence fetch failed ({status})")
        return json.loads(data.decode("utf-8"))

    def wait_events(
        self, since_head: str, wait_seconds: float = 0.0
    ) -> Tuple[str, List[RemoteBlob]]:
        since = int(since_head) if since_head and since_head.isdigit() else 0
        wait = max(0.0, min(float(wait_seconds), 30.0))
        status, _, data = self._request(
            "GET",
            f"{self._store_prefix()}/events?since={since}&wait={wait:.3f}",
            timeout=max(self.timeout, wait + 5.0),
        )
        require(status == 200, f"Event wait failed ({status})")
        payload = json.loads(data.decode("utf-8"))
        self._record_generation(payload)
        head = str(payload["head"])
        blobs = [
            RemoteBlob(
                path=ev["path"],
                digest=ev["digest"],
                size=int(ev.get("size", 0)),
                seq=int(ev["seq"]),
            )
            for ev in payload.get("events", [])
        ]
        return head, blobs
