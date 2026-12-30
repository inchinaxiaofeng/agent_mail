"""Declarative toolkit suite manifest and local status/install entrypoints.

Each tool in the suite lives in its own independent repository and communicates
over thin local protocols (HTTP /api/v1, CLI, or shared desktop HUD host).
"""

from __future__ import annotations

from pathlib import Path
import shutil
import socket
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import __version__
from .store import ValidationError

SUITE_MANIFEST: Tuple[Dict[str, Any], ...] = (
    {
        "id": "agent_mail",
        "name": "Agent Mail",
        "repo": "inchinaxiaofeng/AgentMail",
        "role": "Multi-agent mail store, CLI, MCP server, and /api/v1 backend",
        "required": True,
        "binaries": ["amail", "amail-web"],
        "ports": [{"name": "amail-web", "host": "127.0.0.1", "port": 8765}],
        "install_commands": [
            ["python3", "-m", "pip", "install", "--upgrade", "git+https://github.com/inchinaxiaofeng/AgentMail.git"]
        ],
        "install_hint": "python3 -m pip install --upgrade git+https://github.com/inchinaxiaofeng/AgentMail.git",
    },
    {
        "id": "glass-island",
        "name": "Glass Island",
        "repo": "inchinaxiaofeng/GlassIsland",
        "role": "Shared desktop floating HUD host for mail badges, reviews, and quick views",
        "required": False,
        "binaries": ["glass-island"],
        "app_bundles": ["/Applications/GlassIsland.app", "~/Applications/GlassIsland.app"],
        "ports": [],
        "install_commands": [],
        "install_hint": "Download the signed release from https://github.com/inchinaxiaofeng/GlassIsland/releases",
    },
    {
        "id": "clawd-studio-kit",
        "name": "Clawd Studio Kit",
        "repo": "inchinaxiaofeng/clawd-studio-kit",
        "role": "Local studio HUD & workflow companion (agy-hud on port 23338)",
        "required": False,
        "binaries": ["agy-hud"],
        "ports": [{"name": "agy-hud", "host": "127.0.0.1", "port": 23338}],
        "install_commands": [],
        "install_hint": "Clone and install from https://github.com/inchinaxiaofeng/clawd-studio-kit",
    },
    {
        "id": "relay",
        "name": "TreeV4 Relay",
        "repo": "inchinaxiaofeng/TreeV4",
        "role": "Remote transport relay / cross-machine tunnel bridge",
        "required": False,
        "binaries": ["tree-relay", "amail-relay"],
        "ports": [],
        "install_commands": [],
        "install_hint": "Install from https://github.com/inchinaxiaofeng/TreeV4",
    },
    {
        "id": "ppt-squad",
        "name": "PPT Squad (Optional Layer)",
        "repo": None,
        "role": "Optional external collaboration workflow layer mounted via team mailbox",
        "required": False,
        "binaries": [],
        "ports": [],
        "install_commands": [],
        "install_hint": "Optional external collaboration layer; mount via `amail mailbox` when needed.",
    },
)

_MANIFEST_BY_ID: Dict[str, Dict[str, Any]] = {item["id"]: item for item in SUITE_MANIFEST}


def _default_which(cmd: str) -> Optional[str]:
    found = shutil.which(cmd)
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / cmd
    if local_bin.is_file():
        return str(local_bin)
    return None


def _default_port_open(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _default_path_exists(raw_path: str) -> bool:
    try:
        return Path(raw_path).expanduser().exists()
    except OSError:
        return False


def _has_ppt_mailbox() -> bool:
    try:
        from . import mailboxes as mb

        entries = mb.entries()
        return any(
            box.get("enabled") and (alias == "ppt" or "ppt" in str(box.get("repository", "")).lower())
            for alias, box in entries.items()
        )
    except Exception:
        return False


def check_status(
    *,
    which_fn: Callable[[str], Optional[str]] = _default_which,
    port_open_fn: Callable[[str, int], bool] = _default_port_open,
    path_exists_fn: Callable[[str], bool] = _default_path_exists,
    ppt_mounted_fn: Callable[[], bool] = _has_ppt_mailbox,
) -> Dict[str, Any]:
    """Probe local installation and reachability for every suite component."""
    tools: List[Dict[str, Any]] = []
    for item in SUITE_MANIFEST:
        bins = {name: which_fn(name) for name in item.get("binaries", [])}
        found_bins = {k: v for k, v in bins.items() if v}
        bundles = [p for p in item.get("app_bundles", []) if path_exists_fn(p)]
        ports_status: List[Dict[str, Any]] = []
        for p in item.get("ports", []):
            is_open = bool(port_open_fn(p["host"], p["port"]))
            ports_status.append(
                {
                    "name": p["name"],
                    "host": p["host"],
                    "port": p["port"],
                    "reachable": is_open,
                }
            )

        if item["id"] == "ppt-squad":
            installed = bool(ppt_mounted_fn())
            reachable = installed
        else:
            installed = bool(found_bins or bundles)
            reachable = any(p["reachable"] for p in ports_status) if ports_status else installed

        tools.append(
            {
                "id": item["id"],
                "name": item["name"],
                "repo": item["repo"],
                "role": item["role"],
                "required": bool(item["required"]),
                "installed": installed,
                "reachable": reachable,
                "binaries": found_bins,
                "app_bundles": bundles,
                "ports": ports_status,
                "install_hint": item["install_hint"],
            }
        )

    return {
        "suite_version": __version__,
        "model": "independent-repos",
        "tools": tools,
    }


def plan_install(
    tools: Optional[Sequence[str]] = None,
    *,
    dry_run: bool = False,
    runner: Optional[Callable[[List[str]], subprocess.CompletedProcess]] = None,
) -> Dict[str, Any]:
    """Build or execute per-tool install/upgrade guidance without merging repos."""
    selected_ids: List[str]
    if tools:
        selected_ids = []
        for name in tools:
            key = name.strip()
            if key not in _MANIFEST_BY_ID:
                valid = ", ".join(_MANIFEST_BY_ID.keys())
                raise ValidationError(f"Unknown suite tool {name!r}; expected one of: {valid}")
            if key not in selected_ids:
                selected_ids.append(key)
    else:
        selected_ids = [item["id"] for item in SUITE_MANIFEST]

    steps: List[Dict[str, Any]] = []
    exec_fn = runner or (lambda cmd: subprocess.run(cmd, check=False, capture_output=True, text=True))

    for tool_id in selected_ids:
        item = _MANIFEST_BY_ID[tool_id]
        commands = [list(c) for c in item.get("install_commands", [])]
        step: Dict[str, Any] = {
            "id": tool_id,
            "name": item["name"],
            "repo": item["repo"],
            "required": bool(item["required"]),
            "dry_run": bool(dry_run),
            "commands": commands,
            "install_hint": item["install_hint"],
            "status": "planned" if dry_run else "manual",
        }
        if not dry_run and commands:
            results = []
            all_ok = True
            for cmd in commands:
                proc = exec_fn(cmd)
                ok = proc.returncode == 0
                if not ok:
                    all_ok = False
                results.append(
                    {
                        "command": cmd,
                        "returncode": proc.returncode,
                        "stdout": (proc.stdout or "").strip(),
                        "stderr": (proc.stderr or "").strip(),
                    }
                )
            step["status"] = "installed" if all_ok else "failed"
            step["results"] = results
        elif dry_run and not commands:
            step["status"] = "manual"
        steps.append(step)

    return {
        "suite_version": __version__,
        "dry_run": bool(dry_run),
        "steps": steps,
    }


def format_status_text(data: Dict[str, Any]) -> str:
    lines = [f"Agent Mail Toolkit Suite (agent_mail {data['suite_version']})"]
    lines.append("-" * 64)
    for t in data["tools"]:
        state = "installed" if t["installed"] else "not installed"
        port_notes = [
            f"{p['name']}:{p['port']}={'up' if p['reachable'] else 'down'}"
            for p in t.get("ports", [])
        ]
        suffix = f" ({', '.join(port_notes)})" if port_notes else ""
        repo_str = t["repo"] or "external-layer"
        opt = "" if t["required"] else " [optional]"
        lines.append(f"- {t['id']}{opt}: {state}{suffix}  [{repo_str}]")
        if not t["installed"]:
            lines.append(f"    hint: {t['install_hint']}")
    return "\n".join(lines)


def format_install_text(data: Dict[str, Any]) -> str:
    mode = "DRY-RUN" if data["dry_run"] else "INSTALL"
    lines = [f"Agent Mail Toolkit Suite — {mode}"]
    lines.append("-" * 64)
    for s in data["steps"]:
        repo_str = s["repo"] or "external-layer"
        lines.append(f"- {s['id']} ({s['status']}) [{repo_str}]")
        if s["commands"]:
            for cmd in s["commands"]:
                lines.append(f"    cmd: {' '.join(cmd)}")
        else:
            lines.append(f"    guide: {s['install_hint']}")
    return "\n".join(lines)


def handle_suite_cli(args: Any, *, as_json: bool = False, pretty: bool = False) -> int:
    import json

    subcmd = getattr(args, "suite_command", None)
    if subcmd == "status":
        data = check_status()
        if as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2 if pretty else None))
        else:
            print(format_status_text(data))
        return 0
    if subcmd == "install":
        data = plan_install(tools=getattr(args, "tools", None), dry_run=bool(getattr(args, "dry_run", False)))
        if as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2 if pretty else None))
        else:
            print(format_install_text(data))
        failed = any(s.get("status") == "failed" for s in data["steps"])
        return 1 if failed else 0
    raise ValidationError(f"Unknown suite subcommand: {subcmd!r}")
