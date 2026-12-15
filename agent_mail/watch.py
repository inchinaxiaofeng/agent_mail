from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from . import __version__
from .ids import sanitize_token
from .models import Message, utc_now_iso
from .store import AgentMailError, MailStore, NotFoundError, ValidationError, resolve_home
from .sync import SyncError, sync_store

WATCH_AGENT_ID = "agent-mail-watch"
CONFIG_FILENAME = "watch.local.json"
STATE_VERSION = 1

DEFAULT_AGENTS: Tuple[str, ...] = ("agy", "cc", "codex")
DEFAULT_TRIGGER_TYPES: Tuple[str, ...] = (
    "handoff",
    "review.request",
    "question",
    "blocker",
    "plan.propose",
    "decision",
)
DEFAULT_IGNORE_SENDERS: Tuple[str, ...] = (WATCH_AGENT_ID,)
DEFAULT_ESCALATE_TO = "human"
DEFAULT_MAX_AUTO_HOPS = 5
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_MAX_CONCURRENT_AGENTS = 3

SUPPORTED_ADAPTERS: Tuple[str, ...] = ("claude", "codex", "agy", "command")


def _normalize_list(values: Optional[Union[str, Sequence[str]]]) -> List[str]:
    if values is None:
        return []
    raw_items: List[str] = []
    if isinstance(values, str):
        raw_items.append(values)
    else:
        for item in values:
            if item is not None:
                raw_items.append(str(item))
    result: List[str] = []
    seen: Set[str] = set()
    for item in raw_items:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def _is_executable(path: Path) -> bool:
    try:
        return path.is_file() and os.access(str(path), os.X_OK)
    except OSError:
        return False


def _natural_sort_key(text: str) -> List[Any]:
    parts = re.split(r"(\d+)", text)
    key: List[Any] = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return key


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def default_config_path(home: Optional[Union[str, Path]] = None) -> Path:
    return resolve_home(home) / CONFIG_FILENAME


def default_state_path(home: Optional[Union[str, Path]] = None) -> Path:
    return resolve_home(home) / "tmp" / "watch" / "state.json"


def default_logs_dir(home: Optional[Union[str, Path]] = None) -> Path:
    return resolve_home(home) / "tmp" / "watch" / "logs"


def infer_adapter_for_agent(agent_id: str) -> str:
    lower = (agent_id or "").strip().lower()
    if lower in ("cc", "claude", "claude-code", "claude_code"):
        return "claude"
    if lower in ("codex", "openai-codex"):
        return "codex"
    if lower in ("agy", "antigravity", "gemini"):
        return "agy"
    return "command"


def _default_agent_entry(agent_id: str, workspace: str = "") -> Dict[str, Any]:
    adapter = infer_adapter_for_agent(agent_id)
    entry: Dict[str, Any] = {
        "enabled": True,
        "adapter": adapter,
        "binary": "",
        "workspace": workspace,
        "model": "",
        "extra_args": [],
        "session_id": "",
        "plan_workspaces": {},
        "plan_sessions": {},
        "timeout_seconds": None,
        "env": {},
    }
    if adapter == "claude":
        entry["permission_mode"] = "acceptEdits"
    elif adapter == "codex":
        entry["sandbox"] = "workspace-write"
    elif adapter == "agy":
        entry["mode"] = "accept-edits"
    else:
        entry["command_template"] = []
    return entry


def default_watch_config(
    agents: Optional[Sequence[str]] = None,
    workspace: str = "",
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    max_auto_hops: int = DEFAULT_MAX_AUTO_HOPS,
    escalate_to: str = DEFAULT_ESCALATE_TO,
    sync_before_poll: bool = False,
    sync_after_dispatch: bool = False,
    remember_sessions: bool = True,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    max_concurrent_agents: int = DEFAULT_MAX_CONCURRENT_AGENTS,
) -> Dict[str, Any]:
    agent_list = _normalize_list(agents) if agents is not None else list(DEFAULT_AGENTS)
    if not agent_list:
        agent_list = list(DEFAULT_AGENTS)
    clean_workspace = (workspace or "").strip()
    agent_map: Dict[str, Dict[str, Any]] = {}
    for agent_id in agent_list:
        agent_map[agent_id] = _default_agent_entry(agent_id, workspace=clean_workspace)

    return {
        "version": 1,
        "poll_interval": float(poll_interval),
        "max_auto_hops": int(max_auto_hops),
        "escalate_to": (escalate_to or DEFAULT_ESCALATE_TO).strip(),
        "trigger_types": list(DEFAULT_TRIGGER_TYPES),
        "trigger_on_expects_reply": True,
        "ignore_senders": list(DEFAULT_IGNORE_SENDERS),
        "remember_sessions": bool(remember_sessions),
        "sync_before_poll": bool(sync_before_poll),
        "sync_after_dispatch": bool(sync_after_dispatch),
        "timeout_seconds": int(timeout_seconds),
        "max_concurrent_agents": int(max_concurrent_agents),
        "default_workspace": clean_workspace,
        "plan_workspaces": {},
        "plan_sessions": {},
        "agents": agent_map,
    }


def _merge_config_with_defaults(raw: Dict[str, Any]) -> Dict[str, Any]:
    base = default_watch_config()
    merged = copy.deepcopy(base)
    for key in (
        "version",
        "poll_interval",
        "max_auto_hops",
        "escalate_to",
        "trigger_types",
        "trigger_on_expects_reply",
        "ignore_senders",
        "remember_sessions",
        "sync_before_poll",
        "sync_after_dispatch",
        "timeout_seconds",
        "max_concurrent_agents",
        "default_workspace",
    ):
        if key in raw and raw[key] is not None:
            merged[key] = raw[key]

    merged["trigger_types"] = _normalize_list(merged.get("trigger_types"))
    ignore_senders = _normalize_list(merged.get("ignore_senders"))
    if WATCH_AGENT_ID not in ignore_senders:
        ignore_senders.append(WATCH_AGENT_ID)
    merged["ignore_senders"] = ignore_senders

    if isinstance(raw.get("plan_workspaces"), dict):
        merged["plan_workspaces"] = {
            str(k): str(v) for k, v in raw["plan_workspaces"].items() if v is not None
        }
    if isinstance(raw.get("plan_sessions"), dict):
        merged["plan_sessions"] = copy.deepcopy(raw["plan_sessions"])

    if "agents" in raw:
        if not isinstance(raw["agents"], dict):
            raise ValidationError("Watch config 'agents' must be a JSON object")
        agents_out: Dict[str, Dict[str, Any]] = {}
        for agent_id, cfg in raw["agents"].items():
            if not isinstance(cfg, dict):
                raise ValidationError(f"Watch config for agent {agent_id!r} must be a JSON object")
            entry = _default_agent_entry(str(agent_id), workspace=str(merged.get("default_workspace") or ""))
            entry.update(cfg)
            if not entry.get("adapter"):
                entry["adapter"] = infer_adapter_for_agent(str(agent_id))
            if entry["adapter"] not in SUPPORTED_ADAPTERS:
                raise ValidationError(
                    f"Unsupported adapter {entry['adapter']!r} for agent {agent_id!r}; "
                    f"expected one of {SUPPORTED_ADAPTERS}"
                )
            if not isinstance(entry.get("extra_args"), list):
                entry["extra_args"] = []
            if not isinstance(entry.get("plan_workspaces"), dict):
                entry["plan_workspaces"] = {}
            if not isinstance(entry.get("plan_sessions"), dict):
                entry["plan_sessions"] = {}
            if not isinstance(entry.get("env"), dict):
                entry["env"] = {}
            agents_out[str(agent_id)] = entry
        merged["agents"] = agents_out

    return merged


def load_watch_config(
    home: Optional[Union[str, Path]] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Load watch config JSON (falls back to defaults if default file does not exist)."""
    if config_path is not None and str(config_path).strip():
        target = Path(config_path).expanduser().resolve()
        if not target.exists():
            raise NotFoundError(f"Watch config not found: {target}")
    else:
        target = default_config_path(home)
        if not target.exists():
            return default_watch_config()

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"Failed to read watch config {target}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValidationError(f"Expected JSON object in watch config: {target}")
    return _merge_config_with_defaults(raw)


def save_watch_config(
    config: Dict[str, Any],
    home: Optional[Union[str, Path]] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> Path:
    """Atomically persist watch configuration JSON via <store>/tmp + os.replace."""
    store = MailStore(home=home)
    store.init()
    target = (
        Path(config_path).expanduser().resolve()
        if config_path is not None and str(config_path).strip()
        else default_config_path(store.home)
    )
    validated = _merge_config_with_defaults(config)
    store._atomic_write_json(target, validated)
    return target


# ----------------------------------------------------------------------
# Binary discovery
# ----------------------------------------------------------------------


def detect_agent_binary(
    adapter_or_agent: str,
    configured_binary: Optional[str] = None,
    command_template: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """Dynamically discover an executable binary for the given adapter or agent ID."""
    if configured_binary and configured_binary.strip():
        raw = configured_binary.strip()
        candidate = Path(raw).expanduser()
        if _is_executable(candidate):
            return str(candidate.resolve())
        found = shutil.which(raw)
        if found:
            return found
        return None

    adapter = (adapter_or_agent or "").strip().lower()
    if adapter not in SUPPORTED_ADAPTERS:
        adapter = infer_adapter_for_agent(adapter)

    if adapter == "claude":
        found = shutil.which("claude")
        if found:
            return found

        home_dir = Path.home()
        fixed_path = (
            home_dir
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude-code-fixed"
            / "a"
            / "claude.app"
            / "Contents"
            / "MacOS"
            / "claude"
        )
        if _is_executable(fixed_path):
            return str(fixed_path)

        claude_code_root = home_dir / "Library" / "Application Support" / "Claude" / "claude-code"
        if claude_code_root.exists():
            matches = [
                p
                for p in claude_code_root.glob("*/*/claude.app/Contents/MacOS/claude")
                if _is_executable(p)
            ]
            if matches:
                matches.sort(key=lambda p: _natural_sort_key(str(p)))
                return str(matches[-1])
        return None

    if adapter == "codex":
        found = shutil.which("codex")
        if found:
            return found
        for fallback in (Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex")):
            if _is_executable(fallback):
                return str(fallback)
        return None

    if adapter == "agy":
        found = shutil.which("agy")
        if found:
            return found
        app_helper = Path("/Applications/Gemini.app/Contents/Helpers/agy")
        if _is_executable(app_helper):
            return str(app_helper)
        return None

    if adapter == "command":
        if command_template and len(command_template) > 0:
            exe = str(command_template[0]).strip()
            if not exe:
                return None
            if "{" in exe and "}" in exe:
                return exe
            candidate = Path(exe).expanduser()
            if _is_executable(candidate):
                return str(candidate.resolve())
            return shutil.which(exe)
        return None

    return None


# ----------------------------------------------------------------------
# Prompt builder & session extraction
# ----------------------------------------------------------------------


def _msg_to_dict(msg: Union[Message, Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(msg, Message):
        return msg.to_dict(include_body=True)
    return dict(msg)


def build_trigger_prompt(
    msg: Union[Message, Dict[str, Any]],
    agent_id: str,
    store_home: Union[str, Path],
    plan_summary: Optional[Dict[str, Any]] = None,
) -> str:
    """Build a crisp, self-contained prompt with redline and anti-loop guardrails."""
    m = _msg_to_dict(msg)
    msg_id = str(m.get("id") or "")
    thread_id = str(m.get("thread_id") or msg_id)
    plan_id = str(m.get("plan_id") or "")
    from_agent = str(m.get("from", m.get("from_agent", "")))
    to_list = ", ".join(m.get("to") or [])
    cc_list = ", ".join(m.get("cc") or [])
    msg_type = str(m.get("type") or "note")
    priority = str(m.get("priority") or "normal")
    expects_reply = bool(m.get("expects_reply", False))
    subject = str(m.get("subject") or "")
    body = str(m.get("body") or "").strip()
    repo = str(m.get("repo") or "")
    branch = str(m.get("branch") or "")
    commit = str(m.get("commit") or "")
    touched_files = m.get("touched_files") or []
    refs = m.get("refs") or []

    lines: List[str] = [
        f"You are agent `{agent_id}`, triggered automatically by `agent-mail-watch` to handle an incoming agent_mail message.",
        f"Mailbox store (`AGENT_MAIL_HOME`): `{store_home}`",
        "",
        "## Incoming Message",
        f"- id: `{msg_id}`",
        f"- thread_id: `{thread_id}`",
    ]
    if plan_id:
        lines.append(f"- plan_id: `{plan_id}`")
    lines.extend(
        [
            f"- from: `{from_agent}`",
            f"- to: `{to_list}`",
        ]
    )
    if cc_list:
        lines.append(f"- cc: `{cc_list}`")
    lines.extend(
        [
            f"- type: `{msg_type}`",
            f"- priority: `{priority}`",
            f"- expects_reply: `{str(expects_reply).lower()}`",
        ]
    )
    if repo:
        lines.append(f"- repo: `{repo}`")
    if branch:
        lines.append(f"- branch: `{branch}`")
    if commit:
        lines.append(f"- commit: `{commit}`")
    if touched_files:
        lines.append(f"- touched_files: `{', '.join(str(x) for x in touched_files)}`")
    if refs:
        lines.append(f"- refs: `{', '.join(str(x) for x in refs)}`")
    lines.extend(
        [
            f"- subject: {subject}",
            "",
            "### Body",
            body if body else "(empty body)",
        ]
    )

    if plan_summary:
        p_id = plan_summary.get("id", plan_id)
        p_title = plan_summary.get("title", "")
        p_status = plan_summary.get("status", "")
        p_parts = ", ".join(plan_summary.get("participants") or [])
        lines.extend(
            [
                "",
                "## Linked Plan Summary",
                f"- plan_id: `{p_id}` [{p_status}] {p_title}",
            ]
        )
        if p_parts:
            lines.append(f"- participants: `{p_parts}`")
        if plan_summary.get("repo") or plan_summary.get("branch"):
            lines.append(
                f"- repo/branch: `{plan_summary.get('repo') or '-'}` / `{plan_summary.get('branch') or '-'}`"
            )

    lines.extend(
        [
            "",
            "## Required Operating Protocol & Safety Redlines",
            f"1. **Coordinate via agent-mail**: Use the `agent-mail` MCP tools (`mail_thread`, `mail_plan_show`, `mail_claim_list`, `mail_claim_acquire`, `mail_claim_release`, `mail_send`, `mail_ack`) or the `amail` CLI (`AGENT_MAIL_HOME={store_home}`). Read the full thread (`{thread_id}`) if you need prior context.",
            "2. **Respect File Claims**: Before editing shared files, check active claims (`mail_claim_list`) and acquire a lease (`mail_claim_acquire`) on the paths you modify; release your claim when done.",
            "3. **Hard Redlines (Human Approval Required)**: NEVER execute external sends (emails, IM/chat notifications, webhooks, external API mutations), `git push`, destructive deletes (`rm -rf`, hard resets, dropping tables/data), or production job submit/cancel/deploy operations unless there is an explicit `decision` message from `human` approving that action in this thread. If any redline action is needed, prepare the analysis/diff/command plan and ask `human` via a message with `type: \"question\"` and `expects_reply: true`.",
            f"4. **Reply & Acknowledge (Anti-Loop)**: Always acknowledge `{msg_id}` (`mail_ack` / `amail ack {msg_id} --as {agent_id}`) once handled. Reply on thread `{thread_id}` (`reply_to: \"{msg_id}\"`). If your response completes the work and no further peer action is required, send it with `type: \"status\"` and `expects_reply: false` so automated agents do not loop unnecessarily.",
        ]
    )
    return "\n".join(lines) + "\n"


def _search_dict_for_keys(obj: Any, keys: Sequence[str], max_depth: int = 3) -> Optional[str]:
    if max_depth < 0 or not isinstance(obj, dict):
        return None
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if max_depth > 0:
        for nested_key in ("data", "result", "session", "thread", "metadata", "item", "payload"):
            nested = obj.get(nested_key)
            if isinstance(nested, dict):
                found = _search_dict_for_keys(nested, keys, max_depth=max_depth - 1)
                if found:
                    return found
    return None


def extract_session_id(adapter: str, stdout: str) -> Optional[str]:
    """Extract session/thread/conversation ID from CLI JSON or JSONL stdout."""
    text = (stdout or "").strip()
    if not text:
        return None

    if adapter == "claude":
        keys: Tuple[str, ...] = ("session_id",)
    elif adapter == "codex":
        keys = ("thread_id", "session_id")
    elif adapter == "agy":
        keys = ("conversation_id", "session_id", "id")
    else:
        keys = ("session_id", "thread_id", "conversation_id")

    # 1. Try whole stdout as JSON
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            found = _search_dict_for_keys(parsed, keys)
            if found:
                return found
        elif isinstance(parsed, list):
            for item in reversed(parsed):
                if isinstance(item, dict):
                    found = _search_dict_for_keys(item, keys)
                    if found:
                        return found
    except json.JSONDecodeError:
        pass

    # 2. Scan JSONL lines (prefer latest non-empty match)
    latest: Optional[str] = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            found = _search_dict_for_keys(obj, keys)
            if found:
                latest = found
    if latest:
        return latest

    # 3. Fallback: scan embedded JSON objects via raw_decode
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                found = _search_dict_for_keys(obj, keys)
                if found:
                    latest = found
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1

    return latest


def build_adapter_command(
    adapter: str,
    binary: Optional[str],
    prompt: str,
    workspace: str,
    agent_cfg: Dict[str, Any],
    msg: Dict[str, Any],
    agent_id: str,
    store_home: Path,
    session_id: Optional[str] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Build subprocess argv and env for the configured agent adapter."""
    env = dict(os.environ)
    env["AGENT_MAIL_HOME"] = str(store_home)
    env["AGENT_MAIL_AGENT"] = agent_id
    env["AMAIL_MSG_ID"] = str(msg.get("id") or "")
    env["AMAIL_THREAD_ID"] = str(msg.get("thread_id") or msg.get("id") or "")
    env["AMAIL_PLAN_ID"] = str(msg.get("plan_id") or "")
    env["AMAIL_AGENT"] = agent_id
    env["AMAIL_FROM"] = str(msg.get("from", msg.get("from_agent", "")))
    env["AMAIL_TYPE"] = str(msg.get("type") or "")
    env["AMAIL_SUBJECT"] = str(msg.get("subject") or "")
    env["AMAIL_HOME"] = str(store_home)
    env["AMAIL_WORKSPACE"] = workspace
    env["AMAIL_SESSION_ID"] = session_id or ""
    env["AMAIL_PROMPT"] = prompt

    extra_env = agent_cfg.get("env") or {}
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            if v is not None:
                env[str(k)] = str(v)

    extra_args = [str(a) for a in (agent_cfg.get("extra_args") or []) if str(a) != ""]
    model = str(agent_cfg.get("model") or "").strip()

    if adapter == "claude":
        if not binary:
            raise ValidationError(f"No claude binary found for agent {agent_id!r}")
        permission_mode = str(agent_cfg.get("permission_mode") or "acceptEdits").strip()
        cmd = [binary, "-p"]
        if session_id:
            cmd.extend(["--resume", session_id])
        cmd.extend(
            [
                "--output-format",
                "json",
                "--permission-mode",
                permission_mode,
                "--permission-prompts",
                "none",
            ]
        )
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra_args)
        cmd.append(prompt)
        return cmd, env

    if adapter == "codex":
        if not binary:
            raise ValidationError(f"No codex binary found for agent {agent_id!r}")
        sandbox = str(agent_cfg.get("sandbox") or "workspace-write").strip()
        if session_id:
            cmd = [binary, "exec", "resume", session_id, "--json"]
        else:
            cmd = [
                binary,
                "exec",
                "-C",
                workspace,
                "-s",
                sandbox,
                "--approve-for-me",
                "--json",
            ]
        if model:
            cmd.extend(["-m", model])
        cmd.extend(extra_args)
        cmd.append(prompt)
        return cmd, env

    if adapter == "agy":
        if not binary:
            raise ValidationError(f"No agy binary found for agent {agent_id!r}")
        mode = str(agent_cfg.get("mode") or "accept-edits").strip()
        cmd = [binary, "-p", prompt]
        if session_id:
            cmd.extend(["--resume", session_id])
        cmd.extend(["--output-format", "json", "--mode", mode])
        if not session_id:
            cmd.extend(["--add-dir", workspace])
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra_args)
        return cmd, env

    if adapter == "command":
        template = agent_cfg.get("command_template") or []
        if not isinstance(template, list) or not template:
            raise ValidationError(
                f"Agent {agent_id!r} uses 'command' adapter but 'command_template' is empty"
            )
        fmt_vars = _SafeFormatDict(
            msg_id=str(msg.get("id") or ""),
            thread_id=str(msg.get("thread_id") or msg.get("id") or ""),
            plan_id=str(msg.get("plan_id") or ""),
            agent=agent_id,
            from_agent=str(msg.get("from", msg.get("from_agent", ""))),
            msg_type=str(msg.get("type") or ""),
            subject=str(msg.get("subject") or ""),
            workspace=workspace,
            session_id=session_id or "",
            home=str(store_home),
            prompt=prompt,
        )
        cmd = [str(part).format_map(fmt_vars) for part in template]
        cmd.extend(extra_args)
        return cmd, env

    raise ValidationError(f"Unsupported adapter: {adapter!r}")


# ----------------------------------------------------------------------
# Doctor report
# ----------------------------------------------------------------------


def doctor_report(
    home: Optional[Union[str, Path]] = None,
    config_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Inspect local store, watch config, and discovered agent binaries."""
    store = MailStore(home=home)
    cfg_path = (
        Path(config_path).expanduser().resolve()
        if config_path is not None and str(config_path).strip()
        else default_config_path(store.home)
    )
    config = load_watch_config(home=store.home, config_path=config_path)

    gitignore_lines: Set[str] = set()
    if store.gitignore_path.exists():
        try:
            gitignore_lines = {
                line.strip()
                for line in store.gitignore_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
        except OSError:
            gitignore_lines = set()
    required_ignores = ("tmp/", "*.tmp", "*.local.json")
    missing_ignores = [item for item in required_ignores if item not in gitignore_lines]

    agents_report: Dict[str, Any] = {}
    all_enabled_ready = True
    enabled_count = 0

    for agent_id, agent_cfg in (config.get("agents") or {}).items():
        enabled = bool(agent_cfg.get("enabled", True))
        adapter = str(agent_cfg.get("adapter") or infer_adapter_for_agent(agent_id))
        configured_bin = str(agent_cfg.get("binary") or "").strip()
        template = agent_cfg.get("command_template") if adapter == "command" else None
        detected = detect_agent_binary(
            adapter,
            configured_binary=configured_bin or None,
            command_template=template,
        )
        workspace = str(agent_cfg.get("workspace") or config.get("default_workspace") or "").strip()
        issues: List[str] = []
        if adapter == "command" and not template:
            issues.append("command_template is empty")
        if not detected:
            issues.append(f"binary not found for adapter '{adapter}'")
        if workspace:
            ws_path = Path(workspace).expanduser()
            if not ws_path.is_dir():
                issues.append(f"configured workspace does not exist: {workspace}")

        available = bool(detected) and not (adapter == "command" and not template)
        if enabled:
            enabled_count += 1
            if not available:
                all_enabled_ready = False

        agents_report[agent_id] = {
            "enabled": enabled,
            "adapter": adapter,
            "configured_binary": configured_bin or None,
            "detected_binary": detected,
            "available": available,
            "workspace": workspace or None,
            "issues": issues,
        }

    return {
        "ok": enabled_count > 0 and all_enabled_ready,
        "home": str(store.home),
        "node": store.node,
        "store_initialized": store.meta_path.exists(),
        "git_enabled": (store.home / ".git").exists(),
        "gitignore_ok": len(missing_ignores) == 0,
        "missing_gitignore_entries": missing_ignores,
        "config_path": str(cfg_path),
        "config_exists": cfg_path.exists(),
        "state_path": str(default_state_path(store.home)),
        "logs_dir": str(default_logs_dir(store.home)),
        "python_version": platform.python_version(),
        "settings": {
            "poll_interval": config.get("poll_interval", DEFAULT_POLL_INTERVAL),
            "max_auto_hops": config.get("max_auto_hops", DEFAULT_MAX_AUTO_HOPS),
            "escalate_to": config.get("escalate_to", DEFAULT_ESCALATE_TO),
            "trigger_types": config.get("trigger_types", list(DEFAULT_TRIGGER_TYPES)),
            "trigger_on_expects_reply": bool(config.get("trigger_on_expects_reply", True)),
            "ignore_senders": config.get("ignore_senders", list(DEFAULT_IGNORE_SENDERS)),
            "remember_sessions": bool(config.get("remember_sessions", True)),
            "sync_before_poll": bool(config.get("sync_before_poll", False)),
            "sync_after_dispatch": bool(config.get("sync_after_dispatch", False)),
            "timeout_seconds": int(config.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
            "max_concurrent_agents": int(
                config.get("max_concurrent_agents", DEFAULT_MAX_CONCURRENT_AGENTS)
            ),
        },
        "agents": agents_report,
    }


# ----------------------------------------------------------------------
# MailWatcher
# ----------------------------------------------------------------------


@dataclass
class _DispatchCandidate:
    agent_id: str
    agent_cfg: Dict[str, Any]
    msg: Dict[str, Any]
    plan_summary: Optional[Dict[str, Any]] = None


class MailWatcher:
    """Mail-triggered multi-agent dispatcher with idempotency and circuit breaker."""

    def __init__(
        self,
        home: Optional[Union[str, Path]] = None,
        node: Optional[str] = None,
        config_path: Optional[Union[str, Path]] = None,
        config: Optional[Dict[str, Any]] = None,
        agents_filter: Optional[Sequence[str]] = None,
        max_auto_hops: Optional[int] = None,
        poll_interval: Optional[float] = None,
        quiet: bool = False,
    ) -> None:
        self.store = MailStore(home=home, node=node)
        self.config_path = (
            Path(config_path).expanduser().resolve()
            if config_path is not None and str(config_path).strip()
            else default_config_path(self.store.home)
        )
        loaded = (
            _merge_config_with_defaults(config)
            if config is not None
            else load_watch_config(home=self.store.home, config_path=config_path)
        )
        if max_auto_hops is not None:
            loaded["max_auto_hops"] = int(max_auto_hops)
        if poll_interval is not None:
            loaded["poll_interval"] = float(poll_interval)
        self.config: Dict[str, Any] = loaded

        self.agents_filter: Optional[Set[str]] = (
            set(_normalize_list(agents_filter)) if agents_filter else None
        )
        self.quiet = quiet

        self.state_path: Path = default_state_path(self.store.home)
        self.logs_dir: Path = default_logs_dir(self.store.home)

        self._state_lock = threading.Lock()
        self._agent_locks_guard = threading.Lock()
        self._agent_locks: Dict[str, threading.Lock] = {}
        self._stop_event = threading.Event()

    # ------------------------------------------------------------------
    # State management
    # ------------------------------------------------------------------

    def _empty_state(self) -> Dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "updated_at": utc_now_iso(),
            "dispatched": {},
            "thread_hops": {},
            "sessions": {},
        }

    def _load_state_unlocked(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return self._empty_state()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self._empty_state()
        if not isinstance(raw, dict):
            return self._empty_state()
        state = self._empty_state()
        state["updated_at"] = str(raw.get("updated_at") or state["updated_at"])
        if isinstance(raw.get("dispatched"), dict):
            state["dispatched"] = raw["dispatched"]
        if isinstance(raw.get("thread_hops"), dict):
            state["thread_hops"] = raw["thread_hops"]
        if isinstance(raw.get("sessions"), dict):
            state["sessions"] = raw["sessions"]
        return state

    def _save_state_unlocked(self, state: Dict[str, Any]) -> None:
        state["version"] = STATE_VERSION
        state["updated_at"] = utc_now_iso()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.store._atomic_write_json(self.state_path, state)

    def _dispatch_key(self, msg_id: str, agent_id: str) -> str:
        return f"{msg_id}::{agent_id}"

    def _get_agent_lock(self, agent_id: str) -> threading.Lock:
        with self._agent_locks_guard:
            lock = self._agent_locks.get(agent_id)
            if lock is None:
                lock = threading.Lock()
                self._agent_locks[agent_id] = lock
            return lock

    def _log(self, text: str) -> None:
        if not self.quiet:
            print(text, file=sys.stderr, flush=True)

    # ------------------------------------------------------------------
    # Resolution helpers
    # ------------------------------------------------------------------

    def _enabled_agents(self) -> List[Tuple[str, Dict[str, Any]]]:
        result: List[Tuple[str, Dict[str, Any]]] = []
        agents_cfg = self.config.get("agents") or {}
        for agent_id, cfg in agents_cfg.items():
            if not bool(cfg.get("enabled", True)):
                continue
            if self.agents_filter is not None and agent_id not in self.agents_filter:
                continue
            result.append((agent_id, cfg))
        return result

    def _resolve_workspace(self, agent_cfg: Dict[str, Any], msg: Dict[str, Any]) -> str:
        plan_id = str(msg.get("plan_id") or "").strip()
        if plan_id:
            agent_pws = agent_cfg.get("plan_workspaces") or {}
            if isinstance(agent_pws, dict) and agent_pws.get(plan_id):
                return str(Path(str(agent_pws[plan_id])).expanduser())
            global_pws = self.config.get("plan_workspaces") or {}
            if isinstance(global_pws, dict) and global_pws.get(plan_id):
                return str(Path(str(global_pws[plan_id])).expanduser())

        msg_repo = str(msg.get("repo") or "").strip()
        if msg_repo:
            repo_path = Path(msg_repo).expanduser()
            try:
                if repo_path.is_dir():
                    return str(repo_path.resolve())
            except OSError:
                pass

        configured_ws = str(
            agent_cfg.get("workspace") or self.config.get("default_workspace") or ""
        ).strip()
        if configured_ws:
            return str(Path(configured_ws).expanduser())

        return os.getcwd()

    def _resolve_session_id(
        self,
        agent_id: str,
        agent_cfg: Dict[str, Any],
        msg: Dict[str, Any],
        state: Dict[str, Any],
    ) -> Optional[str]:
        plan_id = str(msg.get("plan_id") or "").strip()
        thread_id = str(msg.get("thread_id") or msg.get("id") or "").strip()

        # 1. Explicit plan_sessions[plan_id]
        if plan_id:
            agent_ps = agent_cfg.get("plan_sessions") or {}
            if isinstance(agent_ps, dict) and agent_ps.get(plan_id):
                return str(agent_ps[plan_id]).strip()
            global_ps = self.config.get("plan_sessions") or {}
            if isinstance(global_ps, dict) and plan_id in global_ps:
                entry = global_ps[plan_id]
                if isinstance(entry, dict) and entry.get(agent_id):
                    return str(entry[agent_id]).strip()
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()

        # 2 & 3. Remembered sessions
        if bool(self.config.get("remember_sessions", True)):
            sessions = state.get("sessions") or {}
            if plan_id:
                plan_key = f"{agent_id}::plan::{plan_id}"
                if sessions.get(plan_key):
                    return str(sessions[plan_key]).strip()
            if thread_id:
                thread_key = f"{agent_id}::thread::{thread_id}"
                if sessions.get(thread_key):
                    return str(sessions[thread_key]).strip()

        # 4. Agent's default session_id
        default_sid = str(agent_cfg.get("session_id") or "").strip()
        if default_sid:
            return default_sid

        # 5. Fresh turn
        return None

    def _latest_human_msg_id(self, thread_id: str, escalate_to: str) -> Optional[str]:
        try:
            thread = self.store.get_thread(thread_id)
            messages = thread.get("messages") or []
        except AgentMailError:
            return None
        latest_id: Optional[str] = None
        for item in messages:
            if str(item.get("from") or "") == escalate_to:
                mid = str(item.get("id") or "")
                if mid and (latest_id is None or mid > latest_id):
                    latest_id = mid
        return latest_id

    def _evaluate_thread_hops(
        self,
        state: Dict[str, Any],
        thread_id: str,
        escalate_to: str,
    ) -> Dict[str, Any]:
        """Return updated hop record after applying the Human Reset Rule."""
        thread_hops = state.setdefault("thread_hops", {})
        rec = dict(
            thread_hops.get(thread_id)
            or {
                "count": 0,
                "last_human_msg_id": None,
                "escalated": False,
                "updated_at": utc_now_iso(),
            }
        )
        latest_human = self._latest_human_msg_id(thread_id, escalate_to)
        prev_human = rec.get("last_human_msg_id")
        if latest_human and (not prev_human or latest_human > str(prev_human)):
            rec["count"] = 0
            rec["escalated"] = False
            rec["last_human_msg_id"] = latest_human
            rec["updated_at"] = utc_now_iso()
        return rec

    def _is_message_eligible(
        self,
        msg_summary: Dict[str, Any],
        agent_id: str,
        state: Dict[str, Any],
    ) -> bool:
        from_agent = str(msg_summary.get("from") or "")
        if from_agent == agent_id:
            return False

        ignore_senders = set(self.config.get("ignore_senders") or [])
        ignore_senders.add(WATCH_AGENT_ID)
        if from_agent in ignore_senders:
            return False

        if bool(msg_summary.get("is_acked", False)):
            return False
        if bool(msg_summary.get("is_archived", False)):
            return False

        msg_id = str(msg_summary.get("id") or "")
        if not msg_id:
            return False
        if self._dispatch_key(msg_id, agent_id) in (state.get("dispatched") or {}):
            return False

        trigger_types = set(self.config.get("trigger_types") or [])
        trigger_on_reply = bool(self.config.get("trigger_on_expects_reply", True))
        msg_type = str(msg_summary.get("type") or "")
        expects_reply = bool(msg_summary.get("expects_reply", False))

        return (msg_type in trigger_types) or (trigger_on_reply and expects_reply)

    def _collect_candidates(self) -> List[_DispatchCandidate]:
        with self._state_lock:
            state = self._load_state_unlocked()

        candidates: List[_DispatchCandidate] = []
        plan_cache: Dict[str, Optional[Dict[str, Any]]] = {}

        for agent_id, agent_cfg in self._enabled_agents():
            try:
                inbox = self.store.list_inbox(
                    agent_id=agent_id,
                    unread_only=False,
                    limit=0,
                    include_sent=False,
                    include_archived=False,
                    include_body=False,
                )
            except AgentMailError:
                continue

            # Process oldest-first for deterministic chronological dispatch
            for summary in reversed(inbox):
                if not self._is_message_eligible(summary, agent_id, state):
                    continue
                try:
                    full_msg = self.store.read_message(summary["id"], agent_id=agent_id)
                except AgentMailError:
                    continue

                plan_summary: Optional[Dict[str, Any]] = None
                plan_id = str(full_msg.get("plan_id") or "").strip()
                if plan_id:
                    if plan_id not in plan_cache:
                        try:
                            plan_cache[plan_id] = self.store.get_plan(plan_id, recent_messages=0)
                        except AgentMailError:
                            plan_cache[plan_id] = None
                    plan_summary = plan_cache[plan_id]

                candidates.append(
                    _DispatchCandidate(
                        agent_id=agent_id,
                        agent_cfg=agent_cfg,
                        msg=full_msg,
                        plan_summary=plan_summary,
                    )
                )

        candidates.sort(key=lambda c: (str(c.msg.get("id") or ""), c.agent_id))
        return candidates

    def _send_breaker_escalation(
        self,
        msg: Dict[str, Any],
        agent_id: str,
        hop_count: int,
        max_auto_hops: int,
        escalate_to: str,
    ) -> Dict[str, Any]:
        msg_id = str(msg.get("id") or "")
        thread_id = str(msg.get("thread_id") or msg_id)
        plan_id = msg.get("plan_id") or None
        subject = str(msg.get("subject") or "")
        body = "\n".join(
            [
                f"Automated dispatch halted by circuit breaker on thread `{thread_id}`.",
                "",
                f"- Triggering message: `{msg_id}` from `{msg.get('from')}` (type=`{msg.get('type')}`)",
                f"- Target agent skipped: `{agent_id}`",
                f"- Recorded auto-hops: `{hop_count}` (limit: `{max_auto_hops}`)",
                "",
                f"Reply in this thread as `{escalate_to}` (or run `amail watch reset-hops {thread_id}`) "
                "to reset the hop counter and resume automated dispatch.",
            ]
        )
        return self.store.send_message(
            from_agent=WATCH_AGENT_ID,
            to=[escalate_to],
            cc=[agent_id],
            subject=f"[Watch Breaker] Auto-hop limit ({max_auto_hops}) reached: {subject}",
            msg_type="blocker",
            priority="high",
            expects_reply=True,
            plan_id=plan_id,
            thread_id=thread_id,
            reply_to=msg_id,
            body=body,
        )

    def _write_dispatch_log(
        self,
        log_path: Path,
        agent_id: str,
        msg: Dict[str, Any],
        workspace: str,
        command: List[str],
        prompt: str,
        stdout: str,
        stderr: str,
        exit_code: Optional[int],
        session_id: Optional[str],
        error: Optional[str],
        started_at: str,
        finished_at: str,
    ) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        rendered_cmd = " ".join(
            f"<prompt:{len(arg)} chars>" if arg == prompt else arg
            for arg in command
        )
        sections = [
            "=== agent-mail-watch dispatch log ===",
            f"agent:      {agent_id}",
            f"msg_id:     {msg.get('id', '')}",
            f"thread_id:  {msg.get('thread_id', '')}",
            f"plan_id:    {msg.get('plan_id') or ''}",
            f"workspace:  {workspace}",
            f"started_at: {started_at}",
            f"finished_at:{finished_at}",
            f"exit_code:  {exit_code}",
            f"session_id: {session_id or ''}",
            f"error:      {error or ''}",
            f"command:    {rendered_cmd}",
            "",
            "--- STDOUT ---",
            stdout or "",
            "",
            "--- STDERR ---",
            stderr or "",
            "",
        ]
        log_path.write_text("\n".join(sections), encoding="utf-8")

    def _execute_candidate(
        self,
        candidate: _DispatchCandidate,
        dry_run: bool = False,
        dry_run_hop_offsets: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        agent_id = candidate.agent_id
        agent_cfg = candidate.agent_cfg
        msg = candidate.msg
        msg_id = str(msg.get("id") or "")
        thread_id = str(msg.get("thread_id") or msg_id)
        plan_id = msg.get("plan_id") or None
        key = self._dispatch_key(msg_id, agent_id)
        max_auto_hops = int(self.config.get("max_auto_hops", DEFAULT_MAX_AUTO_HOPS))
        escalate_to = str(self.config.get("escalate_to") or DEFAULT_ESCALATE_TO).strip()
        adapter = str(agent_cfg.get("adapter") or infer_adapter_for_agent(agent_id))

        workspace = self._resolve_workspace(agent_cfg, msg)
        prompt = build_trigger_prompt(
            msg=msg,
            agent_id=agent_id,
            store_home=self.store.home,
            plan_summary=candidate.plan_summary,
        )
        configured_bin = str(agent_cfg.get("binary") or "").strip() or None
        template = agent_cfg.get("command_template") if adapter == "command" else None
        binary = detect_agent_binary(
            adapter,
            configured_binary=configured_bin,
            command_template=template,
        )

        # Acquire per-agent serial execution lock
        with self._get_agent_lock(agent_id):
            should_escalate = False
            send_escalation_msg = False
            hop_count_before = 0
            resolved_session: Optional[str] = None
            cmd: List[str] = []
            env: Dict[str, str] = {}
            started_at = ""
            log_path = self.logs_dir / f"{msg_id}_{sanitize_token(agent_id)}.log"
            running_record: Dict[str, Any] = {}
            build_error: Optional[str] = None

            with self._state_lock:
                state = self._load_state_unlocked()
                # Re-check idempotency inside lock
                if key in (state.get("dispatched") or {}):
                    return {
                        "msg_id": msg_id,
                        "thread_id": thread_id,
                        "plan_id": plan_id,
                        "agent": agent_id,
                        "status": "skipped_already_dispatched",
                    }

                hop_rec = self._evaluate_thread_hops(state, thread_id, escalate_to)
                hop_count_before = int(hop_rec.get("count", 0))
                if dry_run and dry_run_hop_offsets is not None:
                    hop_count_before += int(dry_run_hop_offsets.get(thread_id, 0))
                resolved_session = self._resolve_session_id(agent_id, agent_cfg, msg, state)

                if hop_count_before >= max_auto_hops:
                    should_escalate = True
                    send_escalation_msg = not bool(hop_rec.get("escalated", False))
                    if not dry_run:
                        hop_rec["escalated"] = True
                        hop_rec["updated_at"] = utc_now_iso()
                        state["thread_hops"][thread_id] = hop_rec
                        now_iso = utc_now_iso()
                        state["dispatched"][key] = {
                            "msg_id": msg_id,
                            "thread_id": thread_id,
                            "plan_id": plan_id,
                            "agent": agent_id,
                            "status": "escalated",
                            "command": [],
                            "workspace": workspace,
                            "started_at": now_iso,
                            "finished_at": now_iso,
                            "exit_code": None,
                            "session_id": resolved_session,
                            "log_file": None,
                            "error": f"Circuit breaker tripped: thread hops ({hop_count_before}) >= max_auto_hops ({max_auto_hops})",
                        }
                        self._save_state_unlocked(state)
                else:
                    try:
                        cmd, env = build_adapter_command(
                            adapter=adapter,
                            binary=binary,
                            prompt=prompt,
                            workspace=workspace,
                            agent_cfg=agent_cfg,
                            msg=msg,
                            agent_id=agent_id,
                            store_home=self.store.home,
                            session_id=resolved_session,
                        )
                    except ValidationError as exc:
                        build_error = str(exc)
                        now_iso = utc_now_iso()
                        fail_record = {
                            "msg_id": msg_id,
                            "thread_id": thread_id,
                            "plan_id": plan_id,
                            "agent": agent_id,
                            "status": "would_fail" if dry_run else "failed",
                            "command": [],
                            "workspace": workspace,
                            "started_at": now_iso,
                            "finished_at": now_iso,
                            "exit_code": None,
                            "session_id": resolved_session,
                            "log_file": None,
                            "error": build_error,
                        }
                        if not dry_run:
                            state["thread_hops"][thread_id] = hop_rec
                            state["dispatched"][key] = fail_record
                            self._save_state_unlocked(state)
                        running_record = fail_record
                    else:
                        if dry_run:
                            if dry_run_hop_offsets is not None:
                                dry_run_hop_offsets[thread_id] = (
                                    int(dry_run_hop_offsets.get(thread_id, 0)) + 1
                                )
                        else:
                            # Atomically reserve hop + mark 'running' before spawning subprocess
                            hop_rec["count"] = hop_count_before + 1
                            hop_rec["updated_at"] = utc_now_iso()
                            state["thread_hops"][thread_id] = hop_rec

                            started_at = utc_now_iso()
                            running_record = {
                                "msg_id": msg_id,
                                "thread_id": thread_id,
                                "plan_id": plan_id,
                                "agent": agent_id,
                                "status": "running",
                                "command": [
                                    f"<prompt:{len(prompt)} chars>" if part == prompt else part
                                    for part in cmd
                                ],
                                "workspace": workspace,
                                "started_at": started_at,
                                "finished_at": None,
                                "exit_code": None,
                                "session_id": resolved_session,
                                "log_file": str(log_path),
                                "error": None,
                            }
                            state["dispatched"][key] = running_record
                            self._save_state_unlocked(state)

            if should_escalate:
                escalation_msg_id: Optional[str] = None
                if not dry_run and send_escalation_msg:
                    try:
                        esc = self._send_breaker_escalation(
                            msg=msg,
                            agent_id=agent_id,
                            hop_count=hop_count_before,
                            max_auto_hops=max_auto_hops,
                            escalate_to=escalate_to,
                        )
                        escalation_msg_id = esc.get("id")
                    except AgentMailError as exc:
                        self._log(f"[watch] escalation send failed: {exc}")
                status = "would_escalate" if dry_run else "escalated"
                self._log(
                    f"[watch] {status} msg={msg_id[:12]} agent={agent_id} "
                    f"thread={thread_id[:12]} hops={hop_count_before}/{max_auto_hops}"
                )
                return {
                    "msg_id": msg_id,
                    "thread_id": thread_id,
                    "plan_id": plan_id,
                    "agent": agent_id,
                    "status": status,
                    "hops": hop_count_before,
                    "max_auto_hops": max_auto_hops,
                    "escalation_msg_id": escalation_msg_id,
                }

            if build_error is not None:
                self._log(f"[watch] error msg={msg_id[:12]} agent={agent_id}: {build_error}")
                return running_record

            if dry_run:
                return {
                    "msg_id": msg_id,
                    "thread_id": thread_id,
                    "plan_id": plan_id,
                    "agent": agent_id,
                    "adapter": adapter,
                    "status": "dry_run",
                    "workspace": workspace,
                    "session_id": resolved_session,
                    "hops_after": hop_count_before + 1,
                    "max_auto_hops": max_auto_hops,
                    "command": [
                        f"<prompt:{len(prompt)} chars>" if part == prompt else part
                        for part in cmd
                    ],
                }

            timeout_val = agent_cfg.get("timeout_seconds")
            timeout_seconds = (
                int(timeout_val)
                if timeout_val is not None
                else int(self.config.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
            )

            self._log(
                f"[watch] dispatch msg={msg_id[:12]} agent={agent_id} adapter={adapter} "
                f"thread={thread_id[:12]} hop={hop_count_before + 1}/{max_auto_hops} ws={workspace}"
            )

            stdout = ""
            stderr = ""
            exit_code: Optional[int] = None
            status = "succeeded"
            error_msg: Optional[str] = None
            cwd = workspace if Path(workspace).is_dir() else os.getcwd()

            try:
                proc = subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds if timeout_seconds > 0 else None,
                )
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
                exit_code = proc.returncode
                if exit_code != 0:
                    status = "failed"
                    detail = (stderr or stdout).strip().splitlines()
                    tail = detail[-1] if detail else f"exit code {exit_code}"
                    error_msg = f"Process exited with code {exit_code}: {tail[:240]}"
            except subprocess.TimeoutExpired as exc:
                stdout = (
                    exc.stdout.decode("utf-8", errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")
                )
                stderr = (
                    exc.stderr.decode("utf-8", errors="replace")
                    if isinstance(exc.stderr, bytes)
                    else (exc.stderr or "")
                )
                status = "timeout"
                error_msg = f"Timed out after {timeout_seconds}s"
            except OSError as exc:
                status = "failed"
                error_msg = f"Failed to execute command: {exc}"

            finished_at = utc_now_iso()
            extracted_sid = extract_session_id(adapter, stdout)
            final_session = extracted_sid or resolved_session

            try:
                self._write_dispatch_log(
                    log_path=log_path,
                    agent_id=agent_id,
                    msg=msg,
                    workspace=workspace,
                    command=cmd,
                    prompt=prompt,
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=exit_code,
                    session_id=final_session,
                    error=error_msg,
                    started_at=started_at,
                    finished_at=finished_at,
                )
            except OSError:
                pass

            final_record = {
                "msg_id": msg_id,
                "thread_id": thread_id,
                "plan_id": plan_id,
                "agent": agent_id,
                "status": status,
                "command": running_record["command"],
                "workspace": workspace,
                "started_at": started_at,
                "finished_at": finished_at,
                "exit_code": exit_code,
                "session_id": final_session,
                "log_file": str(log_path),
                "error": error_msg,
            }

            with self._state_lock:
                state = self._load_state_unlocked()
                state["dispatched"][key] = final_record
                if final_session and bool(self.config.get("remember_sessions", True)):
                    sessions = state.setdefault("sessions", {})
                    if plan_id:
                        sessions[f"{agent_id}::plan::{plan_id}"] = final_session
                    if thread_id:
                        sessions[f"{agent_id}::thread::{thread_id}"] = final_session
                self._save_state_unlocked(state)

            self._log(
                f"[watch] done msg={msg_id[:12]} agent={agent_id} status={status} "
                f"exit={exit_code} session={final_session or '-'}"
            )
            return final_record

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def poll_once(
        self,
        dry_run: bool = False,
        sync_before: Optional[bool] = None,
        sync_after: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Run a single poll cycle and dispatch eligible messages."""
        do_sync_before = (
            bool(self.config.get("sync_before_poll", False))
            if sync_before is None
            else bool(sync_before)
        )
        do_sync_after = (
            bool(self.config.get("sync_after_dispatch", False))
            if sync_after is None
            else bool(sync_after)
        )

        sync_before_result: Optional[Dict[str, Any]] = None
        sync_after_result: Optional[Dict[str, Any]] = None
        sync_errors: List[str] = []

        if do_sync_before and not dry_run:
            try:
                sync_before_result = sync_store(
                    home=self.store.home,
                    pull_only=True,
                    node=self.store.node,
                )
            except SyncError as exc:
                sync_errors.append(f"sync_before: {exc}")
                self._log(f"[watch] sync_before warning: {exc}")

        candidates = self._collect_candidates()
        results: List[Dict[str, Any]] = []

        if candidates:
            if dry_run:
                dry_run_offsets: Dict[str, int] = {}
                for cand in candidates:
                    results.append(
                        self._execute_candidate(
                            cand,
                            dry_run=True,
                            dry_run_hop_offsets=dry_run_offsets,
                        )
                    )
            else:
                # Group by agent_id so each agent runs serially while distinct agents run concurrently
                grouped: Dict[str, List[_DispatchCandidate]] = {}
                for cand in candidates:
                    grouped.setdefault(cand.agent_id, []).append(cand)

                max_workers = max(
                    1,
                    min(
                        int(self.config.get("max_concurrent_agents", DEFAULT_MAX_CONCURRENT_AGENTS)),
                        len(grouped),
                    ),
                )

                def _run_agent_queue(items: List[_DispatchCandidate]) -> List[Dict[str, Any]]:
                    out: List[Dict[str, Any]] = []
                    for item in items:
                        if self._stop_event.is_set():
                            break
                        out.append(self._execute_candidate(item, dry_run=False))
                    return out

                if max_workers == 1:
                    for queue in grouped.values():
                        results.extend(_run_agent_queue(queue))
                else:
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = [
                            pool.submit(_run_agent_queue, queue) for queue in grouped.values()
                        ]
                        for fut in as_completed(futures):
                            results.extend(fut.result())

                results.sort(key=lambda r: (str(r.get("msg_id") or ""), str(r.get("agent") or "")))

        if do_sync_after and not dry_run and results:
            try:
                sync_after_result = sync_store(
                    home=self.store.home,
                    pull_only=False,
                    node=self.store.node,
                )
            except SyncError as exc:
                sync_errors.append(f"sync_after: {exc}")
                self._log(f"[watch] sync_after warning: {exc}")

        return {
            "polled_at": utc_now_iso(),
            "home": str(self.store.home),
            "dry_run": bool(dry_run),
            "watched_agents": [aid for aid, _ in self._enabled_agents()],
            "eligible_count": len(candidates),
            "dispatches": results,
            "sync_before": sync_before_result,
            "sync_after": sync_after_result,
            "sync_errors": sync_errors,
        }

    def run_forever(
        self,
        interval: Optional[float] = None,
        dry_run: bool = False,
        sync_before: Optional[bool] = None,
        sync_after: Optional[bool] = None,
    ) -> int:
        """Continuously poll and dispatch until SIGINT/SIGTERM."""
        poll_secs = float(
            self.config.get("poll_interval", DEFAULT_POLL_INTERVAL)
            if interval is None
            else interval
        )
        if poll_secs <= 0:
            poll_secs = DEFAULT_POLL_INTERVAL

        self._stop_event.clear()

        prev_sigint = None
        prev_sigterm = None
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            def _handle_stop(_signum: int, _frame: Any) -> None:
                self._stop_event.set()

            prev_sigint = signal.signal(signal.SIGINT, _handle_stop)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)
            installed_signals = True

        self._log(
            f"[watch] starting daemon home={self.store.home} "
            f"agents={','.join(aid for aid, _ in self._enabled_agents()) or '(none)'} "
            f"interval={poll_secs}s dry_run={dry_run}"
        )

        try:
            while not self._stop_event.is_set():
                try:
                    self.poll_once(
                        dry_run=dry_run,
                        sync_before=sync_before,
                        sync_after=sync_after,
                    )
                except Exception as exc:
                    self._log(f"[watch] poll error: {exc}")
                if self._stop_event.wait(poll_secs):
                    break
        except KeyboardInterrupt:
            self._stop_event.set()
        finally:
            if installed_signals:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
            self._log("[watch] stopped cleanly.")

        return 0

    def get_status(self, limit: int = 20) -> Dict[str, Any]:
        """Return current watch configuration summary, recent dispatches, hops, and sessions."""
        with self._state_lock:
            state = self._load_state_unlocked()

        dispatched_map = state.get("dispatched") or {}
        records = list(dispatched_map.values())
        records.sort(
            key=lambda r: (str(r.get("started_at") or ""), str(r.get("msg_id") or "")),
            reverse=True,
        )
        if limit and limit > 0:
            recent = records[:limit]
        else:
            recent = records

        counts_by_status: Dict[str, int] = {}
        for rec in records:
            st = str(rec.get("status") or "unknown")
            counts_by_status[st] = counts_by_status.get(st, 0) + 1

        return {
            "home": str(self.store.home),
            "config_path": str(self.config_path),
            "config_exists": self.config_path.exists(),
            "state_path": str(self.state_path),
            "state_exists": self.state_path.exists(),
            "updated_at": state.get("updated_at"),
            "watched_agents": [aid for aid, _ in self._enabled_agents()],
            "max_auto_hops": int(self.config.get("max_auto_hops", DEFAULT_MAX_AUTO_HOPS)),
            "total_dispatches": len(records),
            "counts_by_status": counts_by_status,
            "recent_dispatches": recent,
            "thread_hops": state.get("thread_hops") or {},
            "sessions": state.get("sessions") or {},
        }

    def reset_hops(self, thread_id: str) -> Dict[str, Any]:
        """Reset per-thread circuit breaker hop count for thread_id (supports prefix)."""
        query = (thread_id or "").strip()
        if not query:
            raise ValidationError("thread_id must be non-empty")

        resolved_tid = query
        try:
            thread = self.store.get_thread(query)
            resolved_tid = str(thread.get("thread_id") or query)
        except AgentMailError:
            # Allow resetting a thread ID present directly in local state even if not resolved
            with self._state_lock:
                state = self._load_state_unlocked()
                hops_keys = list((state.get("thread_hops") or {}).keys())
            q_upper = query.upper()
            matches = [k for k in hops_keys if k.upper() == q_upper or k.upper().startswith(q_upper)]
            if len(matches) == 1:
                resolved_tid = matches[0]

        escalate_to = str(self.config.get("escalate_to") or DEFAULT_ESCALATE_TO).strip()
        latest_human = self._latest_human_msg_id(resolved_tid, escalate_to)

        with self._state_lock:
            state = self._load_state_unlocked()
            prev = (state.get("thread_hops") or {}).get(resolved_tid)
            updated = {
                "count": 0,
                "last_human_msg_id": latest_human or (prev.get("last_human_msg_id") if isinstance(prev, dict) else None),
                "escalated": False,
                "updated_at": utc_now_iso(),
            }
            state.setdefault("thread_hops", {})[resolved_tid] = updated
            self._save_state_unlocked(state)

        return {
            "thread_id": resolved_tid,
            "previous": prev,
            "current": updated,
        }


# ----------------------------------------------------------------------
# CLI integration (shared by `amail watch ...` and `amail-watch`)
# ----------------------------------------------------------------------


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _short_id(full_id: str, length: int = 12) -> str:
    return full_id[:length] if full_id else ""


def register_watch_subparsers(
    subparsers: Any,
    common_parent: argparse.ArgumentParser,
) -> None:
    """Attach watch subcommands (init, doctor, run, status, reset-hops) to a subparser."""
    # init
    p_init = subparsers.add_parser(
        "init",
        parents=[common_parent],
        help="Generate machine-local watch.local.json configuration",
    )
    p_init.add_argument(
        "--agents",
        action="append",
        default=None,
        help="Agents to configure (comma-separated or repeatable, default: agy,cc,codex)",
    )
    p_init.add_argument(
        "--workspace",
        default="",
        help="Default workspace directory for triggered agents",
    )
    p_init.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL,
        help=f"Default poll interval in seconds (default: {DEFAULT_POLL_INTERVAL})",
    )
    p_init.add_argument(
        "--max-hops",
        type=int,
        default=DEFAULT_MAX_AUTO_HOPS,
        help=f"Per-thread auto-hop circuit breaker limit (default: {DEFAULT_MAX_AUTO_HOPS})",
    )
    p_init.add_argument(
        "--escalate-to",
        default=DEFAULT_ESCALATE_TO,
        help=f"Agent/human ID to notify when circuit breaker trips (default: {DEFAULT_ESCALATE_TO})",
    )
    p_init.add_argument("--config", default=None, help="Explicit path to write watch config JSON")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing watch config")

    # doctor
    p_doc = subparsers.add_parser(
        "doctor",
        parents=[common_parent],
        help="Check watch config, store .gitignore, and discovered agent binaries",
    )
    p_doc.add_argument("--config", default=None, help="Path to watch config JSON")

    # run
    p_run = subparsers.add_parser(
        "run",
        parents=[common_parent],
        help="Poll mailbox and dispatch triggered agents",
    )
    p_run.add_argument(
        "--agents",
        action="append",
        default=None,
        help="Limit watching to specific agent IDs (comma-separated or repeatable)",
    )
    p_run.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate triggers and print planned commands without spawning or mutating state",
    )
    p_run.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Poll interval in seconds (overrides config)",
    )
    p_run.add_argument(
        "--sync",
        dest="sync_before",
        action="store_true",
        default=None,
        help="Run git pull sync before each poll",
    )
    p_run.add_argument(
        "--sync-after",
        dest="sync_after",
        action="store_true",
        default=None,
        help="Run git sync push after dispatches complete",
    )
    p_run.add_argument(
        "--max-hops",
        type=int,
        default=None,
        help="Override per-thread auto-hop circuit breaker limit",
    )
    p_run.add_argument("--config", default=None, help="Path to watch config JSON")

    # status
    p_status = subparsers.add_parser(
        "status",
        parents=[common_parent],
        help="Show recent dispatches, thread hop counts, and remembered sessions",
    )
    p_status.add_argument("--limit", type=int, default=20, help="Max recent dispatches to show (default: 20)")
    p_status.add_argument("--config", default=None, help="Path to watch config JSON")

    # reset-hops
    p_reset = subparsers.add_parser(
        "reset-hops",
        parents=[common_parent],
        help="Reset circuit-breaker hop counter for a thread",
    )
    p_reset.add_argument("thread_id", help="Thread ID (or unique prefix)")
    p_reset.add_argument("--config", default=None, help="Path to watch config JSON")


def handle_watch_cli(args: argparse.Namespace) -> int:
    """Execute a parsed `amail watch <subcommand>` or `amail-watch <subcommand>` invocation."""
    as_json = bool(getattr(args, "json", False))
    home = getattr(args, "home", None)
    node = getattr(args, "node", None)
    subcmd = getattr(args, "watch_command", None)

    if subcmd == "init":
        store = MailStore(home=home, node=node)
        store.init()
        cfg_path = (
            Path(args.config).expanduser().resolve()
            if getattr(args, "config", None)
            else default_config_path(store.home)
        )
        if cfg_path.exists() and not bool(args.force):
            raise ValidationError(
                f"Watch config already exists at {cfg_path} (pass --force to overwrite)"
            )
        agents = _normalize_list(args.agents) if args.agents else list(DEFAULT_AGENTS)
        cfg = default_watch_config(
            agents=agents,
            workspace=args.workspace or "",
            poll_interval=args.interval,
            max_auto_hops=args.max_hops,
            escalate_to=args.escalate_to,
        )
        saved_path = save_watch_config(cfg, home=store.home, config_path=cfg_path)
        result = {
            "ok": True,
            "config_path": str(saved_path),
            "home": str(store.home),
            "agents": list(cfg["agents"].keys()),
            "config": cfg,
        }
        if as_json:
            _print_json(result)
        else:
            print(f"Initialized watch config: {saved_path}")
            print(f"  agents: {', '.join(result['agents'])}")
            print(f"  max_auto_hops: {cfg['max_auto_hops']}  escalate_to: {cfg['escalate_to']}")
        return 0

    if subcmd == "doctor":
        report = doctor_report(home=home, config_path=getattr(args, "config", None))
        if as_json:
            _print_json(report)
        else:
            print(f"agent_mail watch doctor ({'OK' if report['ok'] else 'ISSUES FOUND'})")
            print(f"  store:   {report['home']} (initialized={report['store_initialized']}, git={report['git_enabled']}, gitignore_ok={report['gitignore_ok']})")
            print(f"  config:  {report['config_path']} (exists={report['config_exists']})")
            print(f"  python:  {report['python_version']}")
            if report["missing_gitignore_entries"]:
                print(f"  WARN: missing .gitignore entries: {', '.join(report['missing_gitignore_entries'])}")
            print("  agents:")
            for aid, info in report["agents"].items():
                state_str = "READY" if info["available"] else "MISSING"
                if not info["enabled"]:
                    state_str = "DISABLED"
                bin_str = info["detected_binary"] or "(not found)"
                print(f"    - {aid} [{state_str}] adapter={info['adapter']} bin={bin_str}")
                for issue in info.get("issues") or []:
                    print(f"        issue: {issue}")
        return 0

    if subcmd == "run":
        watcher = MailWatcher(
            home=home,
            node=node,
            config_path=getattr(args, "config", None),
            agents_filter=getattr(args, "agents", None),
            max_auto_hops=getattr(args, "max_hops", None),
            poll_interval=getattr(args, "interval", None),
            quiet=as_json,
        )
        if bool(args.once):
            res = watcher.poll_once(
                dry_run=bool(args.dry_run),
                sync_before=getattr(args, "sync_before", None),
                sync_after=getattr(args, "sync_after", None),
            )
            if as_json:
                _print_json(res)
            else:
                mode_tag = " [dry-run]" if res["dry_run"] else ""
                print(
                    f"Watch poll{mode_tag}: {res['eligible_count']} eligible, "
                    f"{len(res['dispatches'])} action(s) (agents: {', '.join(res['watched_agents']) or '-'})"
                )
                for item in res["dispatches"]:
                    print(
                        f"  - {_short_id(item.get('msg_id', ''))} -> {item.get('agent')} "
                        f"[{item.get('status')}] ws={item.get('workspace') or '-'}"
                    )
                    if item.get("error"):
                        print(f"      error: {item['error']}")
            return 0

        return watcher.run_forever(
            interval=getattr(args, "interval", None),
            dry_run=bool(args.dry_run),
            sync_before=getattr(args, "sync_before", None),
            sync_after=getattr(args, "sync_after", None),
        )

    if subcmd == "status":
        watcher = MailWatcher(
            home=home,
            node=node,
            config_path=getattr(args, "config", None),
            quiet=True,
        )
        st = watcher.get_status(limit=args.limit)
        if as_json:
            _print_json(st)
        else:
            print(f"Watch status: {st['home']}")
            print(f"  config:     {st['config_path']} (exists={st['config_exists']})")
            print(f"  state:      {st['state_path']} (exists={st['state_exists']})")
            print(f"  agents:     {', '.join(st['watched_agents']) or '-'}")
            print(f"  dispatches: {st['total_dispatches']} {st['counts_by_status']}")
            if st["thread_hops"]:
                print("  thread hops:")
                for tid, h in st["thread_hops"].items():
                    esc = " ESCALATED" if h.get("escalated") else ""
                    print(f"    - {_short_id(tid)}: {h.get('count', 0)}/{st['max_auto_hops']}{esc}")
            if st["recent_dispatches"]:
                print(f"  recent dispatches ({len(st['recent_dispatches'])}):")
                for rec in st["recent_dispatches"]:
                    print(
                        f"    - {_short_id(rec.get('msg_id', ''))} -> {rec.get('agent')} "
                        f"[{rec.get('status')}] exit={rec.get('exit_code')} at {rec.get('started_at')}"
                    )
        return 0

    if subcmd == "reset-hops":
        watcher = MailWatcher(
            home=home,
            node=node,
            config_path=getattr(args, "config", None),
            quiet=True,
        )
        res = watcher.reset_hops(args.thread_id)
        if as_json:
            _print_json(res)
        else:
            print(f"Reset hops for thread {res['thread_id']}: count=0, escalated=False")
        return 0

    raise ValidationError(f"Unknown watch subcommand: {subcmd!r}")


def _build_standalone_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--home",
        default=argparse.SUPPRESS,
        help="Path to agent_mail store (default: $AGENT_MAIL_HOME or ~/.agent_mail)",
    )
    common.add_argument(
        "--node",
        default=argparse.SUPPRESS,
        help="Override node/machine name (default: $AGENT_MAIL_NODE or hostname)",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output machine-readable JSON",
    )

    parser = argparse.ArgumentParser(
        prog="amail-watch",
        description="Mail-triggered multi-agent dispatcher for agent_mail",
        parents=[common],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"amail-watch {__version__}",
    )
    sub = parser.add_subparsers(dest="watch_command", required=True)
    register_watch_subparsers(sub, common)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    subcommands = {"init", "doctor", "run", "status", "reset-hops"}
    if raw_argv and not any(tok in ("-h", "--help", "--version") for tok in raw_argv):
        if not any(tok in subcommands for tok in raw_argv):
            raw_argv = ["run"] + raw_argv

    parser = _build_standalone_parser()
    args = parser.parse_args(raw_argv)
    as_json = bool(getattr(args, "json", False))

    try:
        return handle_watch_cli(args)
    except AgentMailError as exc:
        if as_json:
            _print_json(
                {
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                }
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
