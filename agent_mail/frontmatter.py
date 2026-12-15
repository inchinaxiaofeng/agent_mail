from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple

_INT_RE = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_NUMBER_LIKE_RE = re.compile(
    r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
)
_HEX_OR_OCT_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[0-9]+)$")
_RESERVED_WORDS = {
    "true",
    "false",
    "null",
    "yes",
    "no",
    "on",
    "off",
    "~",
    ".inf",
    "-.inf",
    "+.inf",
    ".nan",
}
_SPECIAL_CHARS = set(":#\"'[]{},&*!|>%@`\n\r\t")


def _needs_quoting(value: str) -> bool:
    if value == "":
        return True
    if value[0].isspace() or value[-1].isspace():
        return True
    if value[0] in ("-", "?", ":"):
        return True
    if value.lower() in _RESERVED_WORDS:
        return True
    if _NUMBER_LIKE_RE.match(value) or _HEX_OR_OCT_RE.match(value):
        return True
    if any(ch in _SPECIAL_CHARS for ch in value):
        return True
    return False


def _format_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    text = str(value)
    if _needs_quoting(text):
        return json.dumps(text, ensure_ascii=False)
    return text


def _parse_quoted_string(token: str) -> str:
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        try:
            loaded = json.loads(token)
            if isinstance(loaded, str):
                return loaded
        except ValueError:
            pass
        # Fallback simple unescape for double-quoted YAML strings
        inner = token[1:-1]
        return (
            inner.replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    if token.startswith("'") and token.endswith("'") and len(token) >= 2:
        return token[1:-1].replace("''", "'")
    return token


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if text == "":
        return None
    if (text.startswith('"') and text.endswith('"') and len(text) >= 2) or (
        text.startswith("'") and text.endswith("'") and len(text) >= 2
    ):
        return _parse_quoted_string(text)

    lower = text.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "~"):
        return None
    if _INT_RE.match(text):
        return int(text)
    return text


def _parse_inline_list(raw: str) -> List[Any]:
    inner = raw[1:-1].strip()
    if not inner:
        return []

    items: List[Any] = []
    buf: List[str] = []
    in_quote: str = ""
    escaped = False

    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quote == '"':
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = ""
            continue
        if in_quote == "'":
            buf.append(ch)
            if ch == "'":
                in_quote = ""
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch == ",":
            token = "".join(buf).strip()
            if token:
                items.append(_parse_scalar(token))
            buf = []
        else:
            buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        items.append(_parse_scalar(tail))
    return items


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse YAML frontmatter and Markdown body from a document string.

    Only consumes a leading frontmatter block starting on line 1 with '---'
    and ending at the first subsequent '---' line, leaving any '---'
    horizontal rules in the body untouched.
    """
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n") and normalized != "---":
        return {}, normalized

    lines = normalized.split("\n")
    end_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break

    if end_idx == -1:
        return {}, normalized

    fm_lines = lines[1:end_idx]
    body_lines = lines[end_idx + 1 :]
    body = "\n".join(body_lines)
    if body.startswith("\n"):
        body = body[1:]

    data: Dict[str, Any] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        if ":" not in line:
            i += 1
            continue

        key_part, val_part = line.split(":", 1)
        key = key_part.strip()
        val = val_part.strip()

        if val == "":
            # Look ahead for block sequence items ("  - item" or "- item")
            items: List[Any] = []
            j = i + 1
            while j < len(fm_lines):
                next_line = fm_lines[j]
                next_stripped = next_line.strip()
                if not next_stripped or next_stripped.startswith("#"):
                    j += 1
                    continue
                if re.match(r"^\s*-\s+", next_line) or next_stripped == "-":
                    item_raw = re.sub(r"^\s*-\s*", "", next_line, count=1)
                    items.append(_parse_scalar(item_raw))
                    j += 1
                else:
                    break
            if items:
                data[key] = items
                i = j
            else:
                data[key] = None
                i += 1
        elif val.startswith("[") and val.endswith("]"):
            data[key] = _parse_inline_list(val)
            i += 1
        else:
            data[key] = _parse_scalar(val)
            i += 1

    return data, body


def dump_frontmatter(data: Dict[str, Any], body: str = "") -> str:
    """Serialize metadata dict and Markdown body into frontmatter format."""
    lines: List[str] = ["---"]
    for key, value in data.items():
        if isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in value:
                    lines.append(f"  - {_format_scalar(item)}")
        else:
            lines.append(f"{key}: {_format_scalar(value)}")
    lines.append("---")

    header = "\n".join(lines) + "\n"
    if body:
        if not body.endswith("\n"):
            body = body + "\n"
        return header + "\n" + body
    return header
