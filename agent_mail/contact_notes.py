"""Local-only private remarks (alias & note) for contacts.

Stored exclusively on the local machine under:
  $AGENT_MAIL_CONFIG_DIR/contact_notes.json  (when set)
  ~/.config/agent-mail/contact_notes.json    (default, alongside mailboxes.json)

NEVER written to shared git stores or signed team directory announcements (all@all).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from . import mailboxes as mb
from .ids import generate_id
from .models import utc_now_iso
from .store import ValidationError
from .sync import _sync_lock

_SCOPE_RE = re.compile(r"^(?:internal|[A-Z0-9]{26})$")
_MAX_ADDR_LEN = 200
_MAX_ALIAS_LEN = 100
_MAX_NOTE_LEN = 500


def notes_path() -> Path:
    """Return the local path to contact_notes.json."""
    env_dir = os.environ.get("AGENT_MAIL_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser() / "contact_notes.json"
    return mb.config().parent / "contact_notes.json"


def _validate_scope(scope: Any) -> str:
    if not isinstance(scope, str) or not _SCOPE_RE.fullmatch(scope.strip()):
        raise ValidationError("Invalid contact note scope (expected 'internal' or store_id)")
    return scope.strip()


def _validate_addr(addr: Any) -> str:
    if not isinstance(addr, str):
        raise ValidationError("Contact address must be a string")
    cleaned = addr.strip()
    if not cleaned or len(cleaned) > _MAX_ADDR_LEN:
        raise ValidationError("Contact address is required and must be <= 200 characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValidationError("Contact address must not contain control characters")
    return cleaned


def _validate_text(value: Any, field: str, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValidationError(f"{field} must be <= {max_len} characters")
    return cleaned


def _read_unlocked(path: Path) -> Dict[str, Dict[str, Dict[str, str]]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError("Invalid local contact_notes.json") from exc
    if not isinstance(raw, dict):
        raise ValidationError("Invalid local contact_notes.json")
    result: Dict[str, Dict[str, Dict[str, str]]] = {}
    for scope, entries in raw.items():
        if not isinstance(scope, str) or not isinstance(entries, dict):
            continue
        scope_map: Dict[str, Dict[str, str]] = {}
        for addr, entry in entries.items():
            if not isinstance(addr, str) or not isinstance(entry, dict):
                continue
            alias = entry.get("alias", "")
            note = entry.get("note", "")
            updated_at = entry.get("updated_at", "")
            if not isinstance(alias, str):
                alias = ""
            if not isinstance(note, str):
                note = ""
            if not isinstance(updated_at, str):
                updated_at = ""
            if alias or note:
                scope_map[addr] = {
                    "alias": alias,
                    "note": note,
                    "updated_at": updated_at,
                }
        if scope_map:
            result[scope] = scope_map
    return result


def _write_atomic(path: Path, data: Dict[str, Dict[str, Dict[str, str]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix("." + generate_id() + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_all() -> Dict[str, Dict[str, Dict[str, str]]]:
    """Return all local contact notes keyed by scope -> address."""
    return _read_unlocked(notes_path())


def get_scope(scope: str) -> Dict[str, Dict[str, str]]:
    """Return all local contact notes for one scope ('internal' or store_id)."""
    clean_scope = _validate_scope(scope)
    return load_all().get(clean_scope, {})


def get_note(scope: str, addr: str) -> Optional[Dict[str, str]]:
    """Return the local note for a single contact, or None if unset."""
    clean_scope = _validate_scope(scope)
    clean_addr = _validate_addr(addr)
    return load_all().get(clean_scope, {}).get(clean_addr)


def set_note(
    scope: str,
    addr: str,
    *,
    alias: str = "",
    note: str = "",
) -> Dict[str, Any]:
    """Set or clear a local contact remark. Empty alias and note deletes the entry."""
    clean_scope = _validate_scope(scope)
    clean_addr = _validate_addr(addr)
    clean_alias = _validate_text(alias, "alias", _MAX_ALIAS_LEN)
    clean_note = _validate_text(note, "note", _MAX_NOTE_LEN)

    path = notes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _sync_lock(path.parent):
        data = _read_unlocked(path)
        scope_map = dict(data.get(clean_scope, {}))
        if not clean_alias and not clean_note:
            scope_map.pop(clean_addr, None)
            if scope_map:
                data[clean_scope] = scope_map
            else:
                data.pop(clean_scope, None)
            _write_atomic(path, data)
            return {
                "scope": clean_scope,
                "address": clean_addr,
                "alias": "",
                "note": "",
                "updated_at": "",
                "deleted": True,
            }

        now = utc_now_iso()
        entry = {
            "alias": clean_alias,
            "note": clean_note,
            "updated_at": now,
        }
        scope_map[clean_addr] = entry
        data[clean_scope] = scope_map
        _write_atomic(path, data)
        return {
            "scope": clean_scope,
            "address": clean_addr,
            "alias": clean_alias,
            "note": clean_note,
            "updated_at": now,
            "deleted": False,
        }
