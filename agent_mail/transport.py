"""Transport abstraction and digest utilities for external Agent Mail stores."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable

SHA256_PREFIX = "sha256:"
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
GIT_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")


def content_digest(raw: bytes, *, scheme: str = "sha256") -> str:
    """Compute a content digest in either `sha256:<hex>` or legacy Git blob SHA-1."""
    if scheme == "sha256":
        return SHA256_PREFIX + hashlib.sha256(raw).hexdigest()
    if scheme == "git-sha1":
        return hashlib.sha1(
            b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
        ).hexdigest()
    raise ValueError(f"Unsupported digest scheme: {scheme}")


def is_valid_digest(value: Any) -> bool:
    """Return True if value is a well-formed `sha256:<hex>` or 40-hex Git SHA-1."""
    return isinstance(value, str) and bool(
        SHA256_RE.fullmatch(value) or GIT_SHA1_RE.fullmatch(value)
    )


def verify_digest(raw: bytes, expected: str) -> bool:
    """Verify raw bytes against either a `sha256:<hex>` or legacy Git SHA-1 digest."""
    if not isinstance(expected, str):
        return False
    if SHA256_RE.fullmatch(expected):
        return content_digest(raw, scheme="sha256") == expected
    if GIT_SHA1_RE.fullmatch(expected):
        return content_digest(raw, scheme="git-sha1") == expected
    return False


@dataclass(frozen=True)
class RemoteBlob:
    """Metadata for a single immutable file entry in a remote mailbox store."""

    path: str
    digest: str
    size: int = 0
    seq: Optional[int] = None


@dataclass(frozen=True)
class SyncResult:
    """Result of one SyncEngine synchronization pass."""

    mailbox: str
    head: str
    received: int
    unsigned: int
    published: int
    pending: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mailbox": self.mailbox,
            "head": self.head,
            "received": self.received,
            "unsigned": self.unsigned,
            "published": self.published,
            "pending": self.pending,
        }


@runtime_checkable
class MailboxTransport(Protocol):
    """Minimal append-only blob/log transport contract for external mailboxes."""

    digest_scheme: str

    def retry_at(self) -> float: ...

    def check_backoff(self) -> float: ...

    def check_access(self) -> None: ...

    def prepare_local(self) -> None: ...

    def check_head(self) -> str: ...

    def fetch_head(self, *, allow_empty: bool = False) -> str: ...

    def verify_ancestor(self, prev_head: str, current_head: str) -> None: ...

    def bootstrap(self, manifest_raw: bytes) -> str: ...

    def fetch_snapshot(
        self,
        head: str,
        *,
        prev_head: str = "",
        prev_files: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, Dict[str, str]]: ...

    def fetch_blob(self, path: str, expected_digest: str) -> bytes: ...

    def cache_quarantined(self, path: str, expected_digest: str, raw: bytes) -> None: ...

    def fetch_quarantined(self, path: str, expected_digest: str) -> bytes: ...

    def append(
        self, base_head: str, files_to_add: Dict[str, bytes]
    ) -> Tuple[str, Dict[str, str]]: ...


def transport_kind(box: Optional[Dict[str, Any]]) -> str:
    """Return the configured transport kind for a mailbox dict."""
    if not isinstance(box, dict):
        return "git-bare"
    cfg = box.get("transport")
    if isinstance(cfg, dict) and isinstance(cfg.get("kind"), str):
        return cfg["kind"]
    return "git-bare"


def get_transport(box: Dict[str, Any], store: Any) -> MailboxTransport:
    """Instantiate the appropriate MailboxTransport for `box`."""
    kind = transport_kind(box)
    if kind == "http-sqlite":
        from .http_transport import HttpSqliteTransport

        return HttpSqliteTransport(box, store)
    if kind == "git-bare":
        from .exchange import GitBareTransport

        return GitBareTransport(box, store)
    from .store import ValidationError

    raise ValidationError(f"Unsupported mailbox transport: {kind}")
