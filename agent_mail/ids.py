from __future__ import annotations

import os
import re
import socket
import threading
import time

_CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RAND_BITS = 80
_RAND_MASK = (1 << _RAND_BITS) - 1

_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def _encode_base32(value: int, length: int) -> str:
    chars = ["0"] * length
    for idx in range(length - 1, -1, -1):
        chars[idx] = _CROCKFORD_ALPHABET[value & 0x1F]
        value >>= 5
    return "".join(chars)


def generate_id() -> str:
    """Generate a 26-character, lexicographically time-sortable ULID-like ID.

    Layout: 48-bit UTC millisecond timestamp (10 Crockford base32 chars) +
    80-bit cryptographic randomness (16 Crockford base32 chars).
    Monotonic within the same millisecond in a single process.
    """
    global _last_ms, _last_rand

    now_ms = int(time.time() * 1000)
    with _lock:
        if now_ms > _last_ms:
            _last_ms = now_ms
            _last_rand = int.from_bytes(os.urandom(10), "big")
        else:
            _last_rand += 1
            if _last_rand > _RAND_MASK:
                _last_ms += 1
                _last_rand = 0
        ms = _last_ms
        rand = _last_rand

    return _encode_base32(ms, 10) + _encode_base32(rand, 16)


def sanitize_token(
    value: str,
    fallback: str = "unknown",
    max_len: int = 64,
    allow_dots: bool = False,
) -> str:
    """Convert an arbitrary string into a safe, filename-friendly token.

    Guarantees no path separators and no double underscores ('__'), so tokens
    can be safely joined with '__' in filenames without delimiter ambiguity.
    """
    raw = (value or "").strip().lower()
    if allow_dots:
        cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw)
        cleaned = re.sub(r"\.{2,}", ".", cleaned)
    else:
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw)

    # Collapse repeated underscores so '__' never appears inside a token.
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = cleaned.strip("-_.")

    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-_.")

    return cleaned or fallback


def default_node() -> str:
    """Return the sanitized node identifier for this machine."""
    env_node = os.environ.get("AGENT_MAIL_NODE", "").strip()
    if env_node:
        return sanitize_token(env_node, fallback="local")
    try:
        host = socket.gethostname()
    except OSError:
        host = "local"
    short_host = host.split(".")[0] if host else "local"
    return sanitize_token(short_host, fallback="local")
