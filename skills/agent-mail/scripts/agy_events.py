#!/usr/bin/env python3
"""Real-time event-driven Agent Mail listener for Antigravity Desktop (`agy`).

Design invariants:
- Single local consumer enforced via exclusive lock (`<home>/tmp/desktop/agy-events.lock`).
- Subscribes to `<home>/messages` and `<home>/tmp/desktop/agy.wake` via macOS `kqueue`
  (automatically degrading to polling on non-macOS / Windows) with periodic fallback refresh.
- Checks `watch.local.json` on startup and every cycle/heartbeat to prevent dual-consumer
  conflicts with `amail watch`.
- In standalone daemon mode, invokes `agy_autopilot_gate.run_gate(..., as_user=False)` by
  default so messages are delivered as normal agent messages using auto-discovered `hub_*.json`
  credentials (override with `--as-user` or `AGENT_MAIL_AGY_AS_USER=1`).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import plistlib
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agy_autopilot_gate as gate
from agent_mail.platform_compat import (
    DirectoryWatcher,
    default_agentapi_path,
    try_lock_file,
    unlock_file,
)
from agent_mail.store import MailStore, resolve_home
from agent_mail.watch import load_watch_config

LABEL = "local.agent-mail.agy-events"
DEFAULT_FALLBACK_INTERVAL = 300.0
DEFAULT_DEBOUNCE_SECONDS = 0.15

LOGGER = logging.getLogger("agy_events")


class LockError(RuntimeError):
    """Raised when another `agy_events` instance already holds the exclusive lock."""


def default_lock_path(home: Path, agent_id: str = "agy") -> Path:
    return Path(home) / "tmp" / "desktop" / f"{agent_id}-events.lock"


def default_wake_path(home: Path, agent_id: str = "agy") -> Path:
    return Path(home) / "tmp" / "desktop" / f"{agent_id}.wake"


def ensure_wake_file(home: Path, agent_id: str = "agy") -> Path:
    """Ensure `<home>/tmp/desktop/<agent>.wake` exists so kqueue/polling can watch it."""
    wake_path = default_wake_path(home, agent_id)
    wake_path.parent.mkdir(parents=True, exist_ok=True)
    if not wake_path.exists():
        fd = os.open(
            str(wake_path),
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.close(fd)
    return wake_path


def resolve_as_user(cli_as_user: Optional[bool] = None) -> bool:
    """Resolve `as_user` for standalone daemon mode (default False)."""
    if cli_as_user is not None:
        return bool(cli_as_user)
    return os.environ.get("AGENT_MAIL_AGY_AS_USER", "0").strip() == "1"


def check_consumer_config(home: Path, agent_id: str = "agy") -> Tuple[bool, str]:
    """Verify `watch.local.json` grants `agy-sidecar` ownership without dual-consumer conflict."""
    config = load_watch_config(home=home)
    local = config.get("agents", {}).get(agent_id, {})
    consumer = str(local.get("consumer") or "")
    enabled = bool(local.get("enabled"))
    if consumer == "watch" and enabled:
        return False, "consumer_conflict"
    if consumer != "agy-sidecar" or not enabled:
        return False, "not_registered"
    return True, "ok"


@contextmanager
def exclusive_lock(lock_path: Path) -> Iterator[Path]:
    """Acquire a non-blocking cross-platform exclusive lock on ``lock_path``."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a", encoding="utf-8")
    try:
        if not try_lock_file(fh, blocking=False):
            raise LockError(f"Another instance already holds {lock_path}")
        try:
            yield lock_path
        finally:
            unlock_file(fh)
    finally:
        fh.close()


def render_launchagent_plist(
    *,
    python_bin: Optional[str] = None,
    script_path: Optional[Path | str] = None,
    home: Optional[Path | str] = None,
    agent_id: str = "agy",
    fallback_interval: float = DEFAULT_FALLBACK_INTERVAL,
    log_path: Optional[Path | str] = None,
) -> bytes:
    """Render a macOS LaunchAgent plist for `agy_events.py` (never writes to ~/Library)."""
    py = python_bin or sys.executable
    script = str(Path(script_path).expanduser() if script_path else Path(__file__).resolve())
    args = [py, "-IB", script, "--agent", agent_id, "--fallback-interval", str(int(fallback_interval))]
    if home is not None:
        args.extend(["--home", str(Path(home).expanduser())])
    log = str(
        Path(log_path).expanduser()
        if log_path
        else (Path.home() / "Library" / "Logs" / "AgentMail" / "agy-events.log")
    )
    path_env = os.pathsep.join(
        dict.fromkeys(
            [
                str(Path(py).parent),
                str(Path.home() / ".local" / "bin"),
                "/opt/homebrew/bin",
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
            ]
        )
    )
    return plistlib.dumps(
        {
            "Label": LABEL,
            "RunAtLoad": True,
            "ThrottleInterval": 30,
            "Umask": 0o077,
            "KeepAlive": {"SuccessfulExit": False},
            "ProgramArguments": args,
            "EnvironmentVariables": {"PATH": path_env},
            "WorkingDirectory": "/",
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }
    )


class _StopSignal:
    def __init__(self) -> None:
        self.requested = False

    def handle(self, signum: int, _frame: Any) -> None:
        LOGGER.info("Received signal %s; shutting down", signum)
        self.requested = True


def _interruptible_sleep(seconds: float, stop: _StopSignal, step: float = 0.05) -> None:
    deadline = time.monotonic() + max(0.0, float(seconds))
    while not stop.requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(step, remaining))


def run_cycle(
    store: MailStore,
    agent_id: str,
    state_dir: Path,
    *,
    as_user: bool = False,
    cooldown_seconds: float = 900.0,
    max_attempts: int = 3,
    max_batch: int = 5,
    model: str = "",
    agentapi_bin: Optional[str] = None,
    timeout_seconds: float = 30.0,
    dry_run: bool = False,
    sessions_file: Optional[Path] = None,
    bindings_file: Optional[Path] = None,
    gate_runner: Callable[..., Dict[str, Any]] = gate.run_gate,
    **extra_gate_kwargs: Any,
) -> Dict[str, Any]:
    """Run one guarded `agy_autopilot_gate.run_gate` cycle after consumer conflict check."""
    ok, status = check_consumer_config(store.home, agent_id)
    if not ok:
        if status == "consumer_conflict":
            LOGGER.warning(
                "Dual-consumer conflict in watch.local.json for agent=%s (owned by watch); skipping",
                agent_id,
            )
        return {
            "agent": agent_id,
            "home": str(store.home),
            "action": status,
            "exit_code": 0,
            "due_count": 0,
            "due_ids": [],
            "dispatched": None,
        }

    resolved_bin = agentapi_bin if agentapi_bin is not None else str(default_agentapi_path())
    return gate_runner(
        store,
        agent_id,
        state_dir,
        cooldown_seconds=cooldown_seconds,
        max_attempts=max_attempts,
        max_batch=max_batch,
        model=model,
        agentapi_bin=resolved_bin,
        timeout_seconds=timeout_seconds,
        dry_run=dry_run,
        as_user=as_user,
        sessions_file=sessions_file,
        bindings_file=bindings_file,
        **extra_gate_kwargs,
    )


def serve(
    store: MailStore,
    agent_id: str,
    state_dir: Path,
    *,
    lock_path: Optional[Path] = None,
    as_user: bool = False,
    fallback_interval: float = DEFAULT_FALLBACK_INTERVAL,
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    poll_interval: float = 0.25,
    cooldown_seconds: float = 900.0,
    max_attempts: int = 3,
    max_batch: int = 5,
    model: str = "",
    agentapi_bin: Optional[str] = None,
    timeout_seconds: float = 30.0,
    dry_run: bool = False,
    sessions_file: Optional[Path] = None,
    bindings_file: Optional[Path] = None,
    once: bool = False,
    stop: Optional[_StopSignal] = None,
    gate_runner: Callable[..., Dict[str, Any]] = gate.run_gate,
    on_cycle: Optional[Callable[[Dict[str, Any]], None]] = None,
    **extra_gate_kwargs: Any,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """Run `agy_events` in `--once` or persistent event-driven daemon mode."""
    resolved_lock = Path(lock_path) if lock_path else default_lock_path(store.home, agent_id)
    with exclusive_lock(resolved_lock):
        if once:
            result = run_cycle(
                store,
                agent_id,
                state_dir,
                as_user=as_user,
                cooldown_seconds=cooldown_seconds,
                max_attempts=max_attempts,
                max_batch=max_batch,
                model=model,
                agentapi_bin=agentapi_bin,
                timeout_seconds=timeout_seconds,
                dry_run=dry_run,
                sessions_file=sessions_file,
                bindings_file=bindings_file,
                gate_runner=gate_runner,
                **extra_gate_kwargs,
            )
            if on_cycle is not None:
                on_cycle(result)
            return int(result.get("exit_code", 0)), result

        stop_sig = stop or _StopSignal()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, stop_sig.handle)
            signal.signal(signal.SIGINT, stop_sig.handle)

        store.messages_dir.mkdir(parents=True, exist_ok=True)
        wake_path = ensure_wake_file(store.home, agent_id)

        last_result: Optional[Dict[str, Any]] = None
        # Subscribe before the initial catch-up so startup cannot miss arrivals.
        with DirectoryWatcher(
            [store.messages_dir, wake_path], poll_interval=poll_interval
        ) as watcher:
            LOGGER.info(
                "agy_events subscribed backend=%s agent=%s home=%s fallback=%.1fs as_user=%s",
                watcher.backend,
                agent_id,
                store.home,
                fallback_interval,
                as_user,
            )
            while not stop_sig.requested:
                try:
                    last_result = run_cycle(
                        store,
                        agent_id,
                        state_dir,
                        as_user=as_user,
                        cooldown_seconds=cooldown_seconds,
                        max_attempts=max_attempts,
                        max_batch=max_batch,
                        model=model,
                        agentapi_bin=agentapi_bin,
                        timeout_seconds=timeout_seconds,
                        dry_run=dry_run,
                        sessions_file=sessions_file,
                        bindings_file=bindings_file,
                        gate_runner=gate_runner,
                        **extra_gate_kwargs,
                    )
                    if on_cycle is not None:
                        on_cycle(last_result)
                except Exception:
                    LOGGER.exception("agy_events cycle failed")

                if stop_sig.requested:
                    break

                triggered = watcher.wait(
                    fallback_interval, stop_check=lambda: stop_sig.requested
                )
                if triggered and not stop_sig.requested and debounce_seconds > 0:
                    _interruptible_sleep(debounce_seconds, stop_sig)

        return 0, last_result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Real-time event-driven Agent Mail daemon for Antigravity Desktop."
    )
    parser.add_argument(
        "--home",
        default=None,
        help="Agent Mail home directory (default: $AGENT_MAIL_HOME or ~/.agent_mail)",
    )
    parser.add_argument(
        "--agent",
        default="agy",
        help="Target agent ID (default: agy)",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Directory for dispatch_state.json (default: <home>/tmp/agy-autopilot)",
    )
    parser.add_argument(
        "--sessions-file",
        default=None,
        help="Path to local sessions.json routing table (default: <state-dir>/sessions.json)",
    )
    parser.add_argument(
        "--lock-file",
        default=None,
        help="Exclusive lock file path (default: <home>/tmp/desktop/<agent>-events.lock)",
    )
    parser.add_argument(
        "--fallback-interval",
        type=float,
        default=DEFAULT_FALLBACK_INTERVAL,
        help="Periodic fallback refresh interval in seconds (default: 300.0)",
    )
    parser.add_argument(
        "--debounce-seconds",
        type=float,
        default=DEFAULT_DEBOUNCE_SECONDS,
        help="Debounce delay after filesystem event wakeup (default: 0.15)",
    )
    parser.add_argument(
        "--cooldown-seconds",
        type=float,
        default=900.0,
        help="Minimum cooldown in seconds between auto-wakeup attempts (default: 900.0)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=3,
        help="Retry limit when allow_redispatch is enabled (default: 3)",
    )
    parser.add_argument(
        "--max-batch",
        type=int,
        default=5,
        help="Maximum due messages dispatched per cycle (default: 5)",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Optional model name passed to agentapi",
    )
    parser.add_argument(
        "--agentapi-bin",
        default=None,
        help="Explicit Desktop agentapi path (default: platform-detected)",
    )
    parser.add_argument(
        "--as-user",
        action="store_true",
        default=None,
        help="Pass --as-user to agentapi send-message (default: False in standalone daemon, or AGENT_MAIL_AGY_AS_USER=1)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single wakeup cycle and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate gate without invoking agentapi or mutating dispatch state",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print cycle result JSON to stdout (with --once)",
    )
    parser.add_argument(
        "--print-plist",
        action="store_true",
        help="Print LaunchAgent plist template to stdout and exit (never writes ~/Library/LaunchAgents)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.print_plist:
        plist_bytes = render_launchagent_plist(
            home=args.home,
            agent_id=args.agent,
            fallback_interval=args.fallback_interval,
        )
        sys.stdout.write(plist_bytes.decode("utf-8"))
        return 0

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    home = resolve_home(args.home)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else (home / "tmp" / "agy-autopilot")
    )
    sessions_file = (
        Path(args.sessions_file).expanduser().resolve()
        if args.sessions_file
        else (state_dir / gate.SESSIONS_FILENAME)
    )
    bindings_file = state_dir / gate.THREAD_BINDINGS_FILENAME
    lock_path = (
        Path(args.lock_file).expanduser().resolve()
        if args.lock_file
        else default_lock_path(home, args.agent)
    )
    as_user = resolve_as_user(args.as_user)
    store = MailStore(home=home)

    try:
        rc, result = serve(
            store,
            args.agent,
            state_dir,
            lock_path=lock_path,
            as_user=as_user,
            fallback_interval=args.fallback_interval,
            debounce_seconds=args.debounce_seconds,
            cooldown_seconds=args.cooldown_seconds,
            max_attempts=args.max_attempts,
            max_batch=args.max_batch,
            model=args.model,
            agentapi_bin=args.agentapi_bin,
            dry_run=args.dry_run,
            sessions_file=sessions_file,
            bindings_file=bindings_file,
            once=args.once,
        )
    except LockError as exc:
        LOGGER.error("%s", exc)
        return 1

    if args.once and args.json and result is not None:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
