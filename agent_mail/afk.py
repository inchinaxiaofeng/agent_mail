"""Local availability preference. Never interpret received mail as a command."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .models import utc_now_iso
from .sync import _file_lock

COMMANDS = {"/afk:on": True, "/afk:off": False}
NOTICE = (
    "本机全局 AFK 已开启。只在原授权内独立推进，必要审批保留，"
    "交付一份不依赖前文的总结。提问前用 amail afk status 复核。"
)


def status(home: Path) -> dict:
    try:
        data = json.loads((home / "tmp" / "afk.json").read_text(encoding="utf-8"))
        if isinstance(data, dict) and type(data.get("enabled")) is bool:
            return {"enabled": data["enabled"], "changed_at": data.get("changed_at")}
    except (OSError, ValueError):
        pass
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
        name = None
        try:
            with NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as temp:
                name = Path(temp.name)
                json.dump(updated, temp)
                temp.flush()
                os.fsync(temp.fileno())
            # Windows requires the temporary file to be closed before replacement.
            os.replace(name, folder / "afk.json")
        finally:
            if name is not None:
                name.unlink(missing_ok=True)
        return updated
