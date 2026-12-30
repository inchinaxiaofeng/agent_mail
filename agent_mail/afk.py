"""Local availability preference. Never interpret received mail as a command."""
from __future__ import annotations

import json
from pathlib import Path

from .models import utc_now_iso
from .platform_compat import atomic_write_text, read_json_safe
from .sync import _file_lock

COMMANDS = {"/afk:on": True, "/afk:off": False}
NOTICE = (
    "本机全局 AFK 已开启。只在原授权内独立推进，必要审批保留，"
    "交付一份不依赖前文的总结。提问前用 amail afk status 复核。"
)


def status(home: Path) -> dict:
    data = read_json_safe(home / "tmp" / "afk.json", default=None)
    if isinstance(data, dict) and type(data.get("enabled")) is bool:
        return {"enabled": data["enabled"], "changed_at": data.get("changed_at")}
    return {"enabled": False, "changed_at": None}


def switch(home: Path, command: str) -> dict:
    if not isinstance(command, str) or command not in COMMANDS:
        raise ValueError("Expected /afk:on or /afk:off")
    folder = home / "tmp"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _file_lock(folder / "afk.lock"):
        current = status(home)
        if current["enabled"] == COMMANDS[command]:
            return current
        updated = {"enabled": COMMANDS[command], "changed_at": utc_now_iso()}
        atomic_write_text(folder / "afk.json", json.dumps(updated), mode=0o600)
        return updated
